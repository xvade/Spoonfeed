"""Offscreen tests for Spoonfeed's native Qt window, dialogs and shortcuts."""

from contextlib import contextmanager
import os
from datetime import date, datetime, timedelta, timezone
import time
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator
import unittest

# Must be selected before Qt creates its single QApplication instance.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDateTimeEdit, QDialog, QLabel, QMessageBox, QPushButton, QToolButton, QWidget
from PySide6.QtCore import QDate, QDateTime, QEvent, QMimeData, QModelIndex, QPoint, QPointF, QSettings, Qt, QTime, QUrl
from PySide6.QtGui import QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QMouseEvent, QPalette, QPixmap
from PySide6.QtTest import QTest
from unittest.mock import patch

from spoonfeed.native import (
    DATABASE_SETTING,
    DEFAULT_DATABASE_PATH,
    PROJECT_ROOT,
    TAG_LABEL_MAXIMUM_WIDTH,
    TASK_DRAG_MIME_TYPE,
    CompletedHistoryWindow,
    ElidedLabel,
    SpoonfeedWindow,
    TagHistoryDialog,
    TagsDialog,
    TaskDialog,
    TaskRow,
    local_midnight,
    quiet_text_style,
    previous_local_midnight,
    run,
    startup_database,
)
from spoonfeed.store import KEEP, Task, utc_now


class NativeWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        # No test listens to the check-off sound. Pointing the window at a
        # missing file keeps it from opening an audio device and keeps the
        # decoder's description of hero.m4a out of the test output.
        silence = patch("spoonfeed.native.CHECK_OFF_SOUND_PATH", Path("no-sound-in-tests.m4a"))
        silence.start()
        self.addCleanup(silence.stop)

    def test_check_off_sound_is_prepared_only_when_its_file_exists(self) -> None:
        with TemporaryDirectory() as directory:
            silent = SpoonfeedWindow(Path(directory) / "silent.db")
            self.addCleanup(silent.close)
            self.assertIsNone(silent.check_off_player)
            silent.play_check_off_sound()  # Must be harmless without a player.

            # Stand-ins for the Qt audio classes: the real ones would start
            # decoding the file in the background and log about it.
            with (
                patch("spoonfeed.native.CHECK_OFF_SOUND_PATH", PROJECT_ROOT / "hero.m4a"),
                patch("spoonfeed.native.QMediaPlayer") as player_class,
                patch("spoonfeed.native.QAudioOutput"),
            ):
                audible = SpoonfeedWindow(Path(directory) / "audible.db")
            self.addCleanup(audible.close)
            player = player_class.return_value
            self.assertIs(audible.check_off_player, player)
            player.setSource.assert_called_once_with(QUrl.fromLocalFile(str(PROJECT_ROOT / "hero.m4a")))
            audible.play_check_off_sound()
            player.play.assert_called_once_with()

    def test_window_shows_visible_task_rows(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            window.store.create_task("Native task")
            window.refresh()

            self.assertEqual(window.windowTitle(), "Spoonfeed — tasks.db")
            self.assertEqual(window.task_layout.count(), 1)
            window.close()

    @staticmethod
    def _settings(directory: str) -> QSettings:
        """Settings kept in a temporary file instead of the user's own."""
        return QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)

    def test_open_database_switches_files_and_remembers_the_choice(self) -> None:
        with TemporaryDirectory() as directory:
            settings = self._settings(directory)
            first_path = Path(directory) / "first.db"
            second_path = Path(directory) / "second.db"
            window = SpoonfeedWindow(first_path, settings)
            self.addCleanup(window.close)
            window.store.create_task("In the first database")
            window.refresh()
            window.open_completed_history()
            self.assertIsNotNone(window.completed_history_window)

            self.assertTrue(window.open_database(second_path))

            self.assertEqual(self._visible_rows(window), [])
            self.assertEqual(window.windowTitle(), "Spoonfeed — second.db")
            self.assertIn(str(second_path.resolve()), window.database_button.toolTip())
            self.assertEqual(settings.value(DATABASE_SETTING), str(second_path.resolve()))
            self.assertTrue(second_path.is_file())
            # The switch starts a fresh undo history; the old database's
            # changes cannot be undone into the new one.
            self.assertFalse(window.store.can_undo)
            window.store.create_task("In the second database")

            self.assertTrue(window.open_database(first_path))
            self.assertEqual([row.task.title for row in self._visible_rows(window)], ["In the first database"])

    def test_open_database_refuses_other_files_and_keeps_the_current_one(self) -> None:
        with TemporaryDirectory() as directory:
            settings = self._settings(directory)
            window = SpoonfeedWindow(Path(directory) / "tasks.db", settings)
            self.addCleanup(window.close)
            window.store.create_task("Still here")
            window.refresh()
            notes = Path(directory) / "notes.txt"
            notes.write_text("Not a database, and longer than a database header would be. " * 4)
            foreign = Path(directory) / "foreign.db"
            connection = sqlite3.connect(foreign)
            connection.execute("CREATE TABLE recipes (name TEXT)")
            connection.commit()
            connection.close()
            before = (notes.read_bytes(), foreign.read_bytes())

            for refused in (notes, foreign, Path(directory) / "missing-folder" / "tasks.db"):
                with patch("spoonfeed.native.QMessageBox.warning") as warning:
                    self.assertFalse(window.open_database(refused))
                warning.assert_called_once()
                self.assertEqual(warning.call_args.args[1], "Could not open database")

            self.assertEqual((notes.read_bytes(), foreign.read_bytes()), before)
            self.assertEqual(window.database_path, Path(directory) / "tasks.db")
            self.assertIsNone(settings.value(DATABASE_SETTING))
            self.assertEqual([row.task.title for row in self._visible_rows(window)], ["Still here"])
            # The store is still the open, working one.
            window.store.create_task("And still usable")

    def test_database_menu_opens_an_existing_file_or_creates_a_new_one(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            self.assertEqual(
                [action.text() for action in window.database_button.menu().actions()],
                ["Open database…", "New database…"],
            )
            other = Path(directory) / "other.db"
            fresh = Path(directory) / "fresh.db"

            # Cancelling either file panel changes nothing.
            with patch("spoonfeed.native.QFileDialog.getOpenFileName", return_value=("", "")):
                window.choose_existing_database()
            with patch("spoonfeed.native.QFileDialog.getSaveFileName", return_value=("", "")):
                window.choose_new_database()
            self.assertEqual(window.database_path, Path(directory) / "tasks.db")

            with patch("spoonfeed.native.QFileDialog.getSaveFileName", return_value=(str(other), "")):
                window.choose_new_database()
            self.assertEqual(window.database_path, other.resolve())
            window.store.create_task("Kept")

            with patch("spoonfeed.native.QFileDialog.getSaveFileName", return_value=(str(fresh), "")):
                window.choose_new_database()
            self.assertEqual(window.database_path, fresh.resolve())

            # "New" never replaces a file that is already there.
            with (
                patch("spoonfeed.native.QFileDialog.getSaveFileName", return_value=(str(other), "")),
                patch("spoonfeed.native.QMessageBox.warning") as warning,
            ):
                window.choose_new_database()
            warning.assert_called_once()
            self.assertEqual(window.database_path, fresh.resolve())

            with patch("spoonfeed.native.QFileDialog.getOpenFileName", return_value=(str(other), "")):
                window.choose_existing_database()
            window.refresh()
            self.assertEqual([row.task.title for row in self._visible_rows(window)], ["Kept"])

    def test_startup_uses_the_argument_then_the_remembered_database_then_the_default(self) -> None:
        with TemporaryDirectory() as directory:
            settings = self._settings(directory)
            remembered = Path(directory) / "remembered.db"

            self.assertEqual(startup_database(None, settings), (DEFAULT_DATABASE_PATH, None))
            self.assertEqual(startup_database(None, None), (DEFAULT_DATABASE_PATH, None))

            settings.setValue(DATABASE_SETTING, str(remembered))
            # Remembered but missing: say so and fall back, without creating it.
            path, notice = startup_database(None, settings)
            self.assertEqual(path, DEFAULT_DATABASE_PATH)
            self.assertIn(str(remembered), notice)
            self.assertFalse(remembered.exists())

            remembered.touch()
            self.assertEqual(startup_database(None, settings), (remembered, None))

            # A command-line path wins for the launch and is not remembered.
            self.assertEqual(startup_database("elsewhere.db", settings), (Path("elsewhere.db"), None))
            self.assertEqual(settings.value(DATABASE_SETTING), str(remembered))

            remembered.write_text("This stopped being a database some time ago. " * 8)
            path, notice = startup_database(None, settings)
            self.assertEqual(path, DEFAULT_DATABASE_PATH)
            self.assertIn("not a database file", notice)

    def test_run_opens_the_database_named_on_the_command_line(self) -> None:
        with TemporaryDirectory() as directory:
            settings = self._settings(directory)
            database = Path(directory) / "named.db"
            opened: list[SpoonfeedWindow] = []

            def remember_window(*arguments: object) -> SpoonfeedWindow:
                opened.append(SpoonfeedWindow(*arguments))  # type: ignore[arg-type]
                return opened[-1]

            with (
                patch("spoonfeed.native.SpoonfeedWindow", side_effect=remember_window),
                patch("spoonfeed.native.QApplication.exec", return_value=0),
            ):
                self.assertEqual(run(["app.py", str(database)], settings), 0)
            self.addCleanup(opened[0].close)
            self.assertEqual(opened[0].database_path, database)
            self.assertIs(opened[0].settings, settings)
            self.assertIsNone(settings.value(DATABASE_SETTING))

            # A path that cannot be opened is reported, and the app exits.
            with (
                patch("spoonfeed.native.QMessageBox.critical") as critical,
                patch("spoonfeed.native.QApplication.exec") as event_loop,
            ):
                self.assertEqual(run(["app.py", str(Path(directory) / "missing" / "x.db")], settings), 2)
            critical.assert_called_once()
            event_loop.assert_not_called()

    def test_rows_show_a_tag_menu_once_tags_exist(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            task = window.store.create_task("Tag me")
            window.refresh()
            row = self._visible_rows(window)[0]
            # With no tags there is nothing to choose, so nothing is shown.
            self.assertIsNone(row.findChild(QToolButton, "task-tag"))

            work = window.store.create_tag("Work")
            window.store.create_tag("Home")
            window.refresh()
            tag_button = self._visible_rows(window)[0].findChild(QToolButton, "task-tag")
            self.assertEqual(tag_button.text(), "Untagged")
            actions = tag_button.menu().actions()
            # The tags to choose from, a separator, and the history entry.
            self.assertEqual(
                [action.text() for action in actions], ["Untagged", "Home", "Work", "", "Tag history…"]
            )
            self.assertEqual([action.isChecked() for action in actions[:3]], [True, False, False])

            actions[2].trigger()

            self.assertEqual(window.store.get_task(task.id).tag_id, work.id)
            tag_button = self._visible_rows(window)[0].findChild(QToolButton, "task-tag")
            self.assertEqual(tag_button.text(), "Work")
            self.assertEqual([action.isChecked() for action in tag_button.menu().actions()[:3]], [False, False, True])

    def test_row_tag_menu_tags_one_repeating_occurrence(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            start = now - timedelta(hours=1, minutes=5)
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            series = window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start, tag_id=work.id,
            )
            window.show_successors_input.setChecked(True)
            rows = self._visible_rows(window)
            self.assertEqual([row.findChild(QToolButton, "task-tag").text() for row in rows], ["Work", "Work"])

            home_action = next(
                action for action in rows[1].findChild(QToolButton, "task-tag").menu().actions() if action.text() == "Home"
            )
            home_action.trigger()

            rows = self._visible_rows(window)
            self.assertEqual([row.findChild(QToolButton, "task-tag").text() for row in rows], ["Work", "Home"])
            self.assertEqual(rows[1].task.tag_id, home.id)
            # The series keeps its default; the edit form starts from it.
            self.assertEqual(window.store.get_task(series.id).tag_id, work.id)
            captured: list[dict] = []

            def capture_dialog(*_arguments: object, **options: object) -> TaskDialog:
                captured.append(options)
                dialog = TaskDialog(window, rows[1].task, tags=options["tags"], selected_tag_id=options["selected_tag_id"])  # type: ignore[arg-type]
                dialog.exec = lambda: QDialog.DialogCode.Rejected  # type: ignore[method-assign]
                return dialog

            with patch("spoonfeed.native.TaskDialog", side_effect=capture_dialog):
                window.open_edit(rows[1].task)
            self.assertEqual(captured[0]["selected_tag_id"], work.id)

    def test_tag_history_is_shown_from_the_row_tag_menu(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            first_change = utc_now().replace(microsecond=0) - timedelta(hours=2)
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            task = window.store.create_task("Tagged twice")
            window.store.set_tag(task.id, work.id, at=first_change)
            window.store.set_tag(task.id, home.id, at=first_change + timedelta(hours=1))
            window.store.delete_tag(home.id, at=first_change + timedelta(hours=2))
            window.refresh()
            shown: list[TagHistoryDialog] = []

            def capture(*arguments: object) -> TagHistoryDialog:
                dialog = TagHistoryDialog(*arguments)  # type: ignore[arg-type]
                dialog.exec = lambda: QDialog.DialogCode.Accepted  # type: ignore[method-assign]
                shown.append(dialog)
                return dialog

            menu = self._visible_rows(window)[0].findChild(QToolButton, "task-tag").menu()
            history_action = next(action for action in menu.actions() if action.text() == "Tag history…")
            with patch("spoonfeed.native.TagHistoryDialog", side_effect=capture):
                history_action.trigger()

            def stamp(moment: object) -> str:
                return moment.astimezone().strftime("%Y-%m-%d %H:%M")  # type: ignore[attr-defined]

            lines = [shown[0].change_list.item(index).text() for index in range(shown[0].change_list.count())]
            self.assertEqual(
                lines,
                [
                    f"{stamp(first_change)} · Untagged → Work",
                    f"{stamp(first_change + timedelta(hours=1))} · Work → Home",
                    f"{stamp(first_change + timedelta(hours=2))} · Home → Untagged (the tag was deleted)",
                ],
            )
            self.assertIn("Current tag: Untagged", [label.text() for label in shown[0].findChildren(QLabel)])

            # A task whose tag never changed says so instead of showing nothing.
            untouched = window.store.create_task("Never retagged")
            empty = TagHistoryDialog(window, untouched, "Untagged", window.store.tag_history(untouched.id))
            self.assertEqual(empty.change_list.count(), 1)
            self.assertIn("has not changed", empty.change_list.item(0).text())

    def test_tag_history_of_an_occurrence_marks_inherited_changes(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now().replace(microsecond=0)
            start = now - timedelta(hours=3, minutes=5)
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            series = window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start,
            )
            window.store.set_tag(series.id, work.id, at=now - timedelta(hours=2))
            window.store.set_tag(series.id, home.id, occurrence_at=start, at=now - timedelta(hours=1))
            window.refresh()
            occurrence = self._visible_rows(window)[0].task

            dialog = TagHistoryDialog(
                window, occurrence, "Home", window.store.tag_history(series.id, occurrence_at=occurrence.occurrence_at)
            )
            lines = [dialog.change_list.item(index).text() for index in range(dialog.change_list.count())]
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].endswith("Untagged → Work (series default)"))
            self.assertTrue(lines[1].endswith("Work → Home"))

    @staticmethod
    @contextmanager
    def _local_time_zone(name: str) -> Iterator[None]:
        """Make ``name`` the computer's time zone for the length of a test."""
        previous = os.environ.get("TZ")
        os.environ["TZ"] = name
        time.tzset()
        try:
            yield
        finally:
            if previous is None:
                del os.environ["TZ"]
            else:
                os.environ["TZ"] = previous
            time.tzset()

    @unittest.skipUnless(hasattr(time, "tzset"), "needs a way to change the time zone")
    def test_times_picked_across_a_daylight_saving_change_are_stored_exactly(self) -> None:
        utc = timezone.utc
        # Los Angeles is 8 hours behind UTC in winter and 7 in summer.
        # Whatever today's date is, one of the two dates below is on the
        # other side of a clock change from it.
        with self._local_time_zone("America/Los_Angeles"):
            editor = QDateTimeEdit()
            for day, expected in (
                (QDate(2027, 1, 15), datetime(2027, 1, 15, 17, 0, tzinfo=utc)),
                (QDate(2027, 7, 15), datetime(2027, 7, 15, 16, 0, tzinfo=utc)),
            ):
                with self.subTest(day=day.toString("yyyy-MM-dd")):
                    editor.setDateTime(QDateTime(day, QTime(9, 0)))
                    stored = TaskDialog._utc_value(editor)
                    self.assertEqual(stored, expected)
                    # Shown again, in the form and on a row, it is still 09:00.
                    again = QDateTime.fromSecsSinceEpoch(int(stored.timestamp()))
                    self.assertEqual(again.toString("yyyy-MM-dd HH:mm"), day.toString("yyyy-MM-dd") + " 09:00")
                    self.assertEqual(stored.astimezone().strftime("%H:%M"), "09:00")

            # The whole form: defer and due dates in the other season.
            with TemporaryDirectory() as directory:
                window = SpoonfeedWindow(Path(directory) / "tasks.db")
                self.addCleanup(window.close)
                dialog = TaskDialog(window)
                dialog.title_input.setText("Across the clock change")
                dialog.due_checkbox.setChecked(True)
                for season, defer_utc, due_utc in ((1, 17, 20), (7, 16, 19)):
                    dialog.defer_input.setDateTime(QDateTime(QDate(2027, season, 15), QTime(9, 0)))
                    dialog.due_input.setDateTime(QDateTime(QDate(2027, season, 15), QTime(12, 0)))
                    values = dialog.values()
                    self.assertEqual(values[2], datetime(2027, season, 15, defer_utc, 0, tzinfo=utc))
                    self.assertEqual(values[7], datetime(2027, season, 15, due_utc, 0, tzinfo=utc))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs a way to change the time zone")
    def test_local_midnight_follows_the_time_zone_rules_of_that_day(self) -> None:
        utc = timezone.utc
        with self._local_time_zone("America/Los_Angeles"):
            # Clocks go forward on 2027-03-14 and back on 2027-11-07, both at
            # 02:00, so the midnight starting each of those days still has
            # the old offset and the next midnight has the new one.
            self.assertEqual(local_midnight(date(2027, 3, 14)), datetime(2027, 3, 14, 8, 0, tzinfo=utc))
            self.assertEqual(local_midnight(date(2027, 3, 15)), datetime(2027, 3, 15, 7, 0, tzinfo=utc))
            self.assertEqual(local_midnight(date(2027, 11, 7)), datetime(2027, 11, 7, 7, 0, tzinfo=utc))
            self.assertEqual(local_midnight(date(2027, 11, 8)), datetime(2027, 11, 8, 8, 0, tzinfo=utc))
        with self._local_time_zone("UTC"):
            self.assertEqual(local_midnight(date(2027, 3, 14)), datetime(2027, 3, 14, tzinfo=utc))

    def test_task_form_offers_tags_and_saves_the_choice(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            # Without tags the form has no tag field and changes no tag.
            # (isHidden, not isVisible: the dialog itself is never shown here.)
            plain_dialog = TaskDialog(window)
            self.assertTrue(plain_dialog.tag_input.isHidden())
            self.assertIs(plain_dialog.selected_tag_id(), KEEP)

            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            dialog = TaskDialog(window, tags=window.store.list_tags(), selected_tag_id=home.id)
            self.assertFalse(dialog.tag_input.isHidden())
            self.assertEqual(dialog.tag_label.text(), "Tag")
            self.assertEqual(
                [dialog.tag_input.itemText(index) for index in range(dialog.tag_input.count())],
                ["Untagged", "Home", "Work"],
            )
            self.assertEqual(dialog.selected_tag_id(), home.id)
            dialog.repeat_checkbox.setChecked(True)
            self.assertEqual(dialog.tag_label.text(), "Default tag for each occurrence")
            dialog.repeat_checkbox.setChecked(False)

            dialog.title_input.setText("Made with a tag")
            dialog.tag_input.setCurrentIndex(dialog.tag_input.findData(work.id))
            with (
                patch("spoonfeed.native.TaskDialog", return_value=dialog),
                patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted),
            ):
                window.open_create()
            created = window.store.list_visible(utc_now())[0]
            self.assertEqual((created.title, created.tag_id), ("Made with a tag", work.id))

            # Editing through a form that names a tag changes it; a form built
            # without the tag list leaves it alone.
            for edit_dialog, expected in (
                (TaskDialog(window, created, tags=window.store.list_tags(), selected_tag_id=home.id), home.id),
                (TaskDialog(window, created), home.id),
                (TaskDialog(window, created, tags=window.store.list_tags(), selected_tag_id=None), None),
            ):
                with (
                    patch("spoonfeed.native.TaskDialog", return_value=edit_dialog),
                    patch.object(edit_dialog, "exec", return_value=QDialog.DialogCode.Accepted),
                ):
                    window.open_edit(created)
                self.assertEqual(window.store.get_task(created.id).tag_id, expected)

    def test_new_tasks_start_with_a_fitting_tag(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            parent = window.store.create_task("Parent", tag_id=work.id)

            self.assertIsNone(window._tag_for_new_task(None))
            self.assertEqual(window._tag_for_new_task(parent), work.id)
            window.tag_filter = {home.id}
            self.assertEqual(window._tag_for_new_task(None), home.id)
            self.assertEqual(window._tag_for_new_task(parent), work.id)
            window.tag_filter = {home.id, None}
            self.assertIsNone(window._tag_for_new_task(None))

    def test_tags_dialog_adds_and_deletes_tags(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            task = window.store.create_task("Tagged")
            dialog = TagsDialog(window, window.store)

            def names() -> list[str]:
                return [dialog.tag_list.item(index).text() for index in range(dialog.tag_list.count())]

            self.assertEqual(names(), ["Untagged"])
            dialog.tag_list.setCurrentRow(0)
            self.assertFalse(dialog.delete_button.isEnabled())

            dialog.name_input.setText("Work")
            QTest.keyClick(dialog.name_input, Qt.Key.Key_Return)
            self.assertEqual(names(), ["Untagged", "Work"])
            self.assertEqual(dialog.name_input.text(), "")
            self.assertEqual([tag.name for tag in window.store.list_tags()], ["Work"])
            # Return added the tag without also closing the dialog.
            self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
            self.assertTrue(dialog.delete_button.isEnabled())

            for bad_name in ("work", "", "Untagged"):
                dialog.name_input.setText(bad_name)
                with patch("spoonfeed.native.QMessageBox.warning") as warning:
                    dialog.add_tag()
                warning.assert_called_once()
            self.assertEqual(names(), ["Untagged", "Work"])

            window.store.set_tag(task.id, window.store.list_tags()[0].id)
            with patch("spoonfeed.native.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
                dialog.delete_selected_tag()
            self.assertEqual(names(), ["Untagged", "Work"])
            with patch("spoonfeed.native.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes) as question:
                dialog.delete_selected_tag()
            self.assertIn("become untagged", question.call_args.args[2])
            self.assertEqual(names(), ["Untagged"])
            self.assertEqual(window.store.list_tags(), [])
            self.assertIsNone(window.store.get_task(task.id).tag_id)
            self.assertFalse(dialog.delete_button.isEnabled())

    def test_tag_filter_hides_other_tags_but_not_tasks_that_are_due(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            window.store.create_task("Untagged task", created_at=now - timedelta(minutes=4))
            window.store.create_task("Work task", created_at=now - timedelta(minutes=3), tag_id=work.id)
            window.store.create_task("Home task", created_at=now - timedelta(minutes=2), tag_id=home.id)
            window.store.create_task(
                "Home task that is due", created_at=now - timedelta(minutes=1), tag_id=home.id,
                defer_at=now - timedelta(minutes=1), due_at=now - timedelta(seconds=1),
            )
            window.refresh()
            self.assertEqual(window.tags_button.text(), "Tags: all…")

            def choose(unchecked: set[str]):
                """Stand in for the user ticking boxes in the tag dialog."""

                def make_dialog(*arguments: object) -> TagsDialog:
                    dialog = TagsDialog(*arguments)  # type: ignore[arg-type]

                    def run_dialog() -> QDialog.DialogCode:
                        for index in range(dialog.tag_list.count()):
                            item = dialog.tag_list.item(index)
                            state = Qt.CheckState.Unchecked if item.text() in unchecked else Qt.CheckState.Checked
                            item.setCheckState(state)
                        return QDialog.DialogCode.Accepted

                    dialog.exec = run_dialog  # type: ignore[method-assign]
                    return dialog

                return patch("spoonfeed.native.TagsDialog", side_effect=make_dialog)

            def titles() -> list[str]:
                return [row.task.title for row in self._visible_rows(window)]

            with choose({"Home", "Untagged"}):
                window.open_tags()
            self.assertEqual(window.tag_filter, {work.id})
            # A single tag is named; several are counted.
            self.assertEqual(window.tags_button.text(), "Tags: Work…")
            self.assertEqual(titles(), ["Work task", "Home task that is due"])

            # The dialog reopens with the current choice, and Show all clears it.
            reopened = TagsDialog(window, window.store, window.tag_filter)
            states = {
                reopened.tag_list.item(index).text(): reopened.tag_list.item(index).checkState() == Qt.CheckState.Checked
                for index in range(reopened.tag_list.count())
            }
            self.assertEqual(states, {"Untagged": False, "Home": False, "Work": True})
            reopened.show_all()
            self.assertIsNone(reopened.shown_tag_ids())

            # Deleting the only tag left in the filter leaves "show nothing but
            # what is due"; deleting the rest makes the filter cover every
            # tag again, which is no filter.
            with choose({"Home"}):
                window.open_tags()
            self.assertEqual(window.tag_filter, {None, work.id})
            self.assertEqual(window.tags_button.text(), "Tags: 2 of 3…")
            self.assertEqual(titles(), ["Untagged task", "Work task", "Home task that is due"])
            window.store.delete_tag(home.id)
            window.refresh()
            self.assertIsNone(window.tag_filter)
            self.assertEqual(window.tags_button.text(), "Tags: all…")
            self.assertEqual(len(titles()), 4)

            # A filter does not follow the window into another database.
            window.tag_filter = {work.id}
            window.open_database(Path(directory) / "other.db")
            self.assertIsNone(window.tag_filter)

    def test_tags_dialog_assigns_and_clears_hotkeys(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            dialog = TagsDialog(window, window.store)
            # Shown as in the app, where the open dialog is what keeps the
            # typed key from also acting as a shortcut of the main window.
            dialog.show()
            self.addCleanup(dialog.close)

            def texts() -> list[str]:
                return [dialog.tag_list.item(index).text() for index in range(dialog.tag_list.count())]

            # Nothing is highlighted yet, so there is no tag to give a key to.
            self.assertFalse(dialog.hotkey_input.isEnabled())
            dialog.tag_list.setCurrentRow(2)  # Work
            self.assertTrue(dialog.hotkey_input.isEnabled())
            QTest.keyClicks(dialog.hotkey_input, "w")
            self.assertEqual(dialog.hotkey_input.text(), "W")
            self.assertEqual(texts(), ["Untagged", "Home", "Work   [W]"])
            self.assertEqual(window.store.tag_hotkeys(), {"W": work.id})

            # "Untagged" is a tag too and takes a hotkey the same way.
            dialog.tag_list.setCurrentRow(0)
            self.assertEqual(dialog.hotkey_input.text(), "")
            QTest.keyClicks(dialog.hotkey_input, "0")
            self.assertEqual(window.store.tag_hotkeys(), {"W": work.id, "0": None})

            # A key the window already uses, and one another tag has, are
            # refused with an explanation, and the field shows what holds.
            dialog.tag_list.setCurrentRow(1)  # Home
            for refused, reason in (("n", "opens a new task"), ("w", 'hotkey of "Work"'), ("0", "Untagged")):
                with patch("spoonfeed.native.QMessageBox.warning") as warning:
                    QTest.keyClicks(dialog.hotkey_input, refused)
                warning.assert_called_once()
                self.assertIn(reason, warning.call_args.args[2])
                self.assertEqual(dialog.hotkey_input.text(), "")
            self.assertIsNone(window.store.list_tags()[0].hotkey)
            QTest.keyClicks(dialog.hotkey_input, "e")
            self.assertEqual(window.store.tag_hotkeys(), {"W": work.id, "0": None, "E": home.id})
            # Typing over an assigned key replaces it; there is no need to
            # clear the field first.
            QTest.keyClicks(dialog.hotkey_input, "r")
            self.assertEqual(dialog.hotkey_input.text(), "R")
            dialog.hotkey_input.setCursorPosition(0)
            QTest.keyClicks(dialog.hotkey_input, "e")
            self.assertEqual(dialog.hotkey_input.text(), "E")
            self.assertEqual(window.store.tag_hotkeys(), {"W": work.id, "0": None, "E": home.id})

            # Emptying the field removes the key; the dialog reopens showing
            # what is stored.
            dialog.tag_list.setCurrentRow(2)
            self.assertEqual(dialog.hotkey_input.text(), "W")
            QTest.keyClick(dialog.hotkey_input, Qt.Key.Key_Backspace)
            self.assertEqual(texts(), ["Untagged   [0]", "Home   [E]", "Work"])
            dialog.close()
            reopened = TagsDialog(window, window.store)
            self.assertEqual(
                [reopened.tag_list.item(index).text() for index in range(reopened.tag_list.count())],
                ["Untagged   [0]", "Home   [E]", "Work"],
            )
            # Deleting still names the tag without its hotkey.
            reopened.tag_list.setCurrentRow(1)
            with patch("spoonfeed.native.QMessageBox.question", return_value=QMessageBox.StandardButton.No) as question:
                reopened.delete_selected_tag()
            self.assertIn('"Home"', question.call_args.args[2])

    def test_tag_hotkey_switches_to_that_tag_alone_and_back(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            work = window.store.create_tag("Work")
            home = window.store.create_tag("Home")
            window.store.set_tag_hotkey(work.id, "w")
            window.store.set_tag_hotkey(home.id, "2")
            window.store.set_tag_hotkey(None, "u")
            window.store.create_task("Untagged task", created_at=now - timedelta(minutes=3))
            window.store.create_task("Work task", created_at=now - timedelta(minutes=2), tag_id=work.id)
            window.store.create_task("Home task", created_at=now - timedelta(minutes=1), tag_id=home.id)
            window.refresh()

            def titles() -> list[str]:
                return [row.task.title for row in self._visible_rows(window)]

            QTest.keyClick(window, Qt.Key.Key_W)
            self.assertEqual(window.tag_filter, {work.id})
            self.assertEqual(titles(), ["Work task"])
            self.assertEqual(window.tags_button.text(), "Tags: Work…")

            # Another tag's key switches straight to that tag.
            QTest.keyClick(window, Qt.Key.Key_2)
            self.assertEqual(titles(), ["Home task"])
            QTest.keyClick(window, Qt.Key.Key_U)
            self.assertEqual(titles(), ["Untagged task"])
            self.assertEqual(window.tags_button.text(), "Tags: Untagged…")

            # The same key again goes back to every tag, like L and H do.
            QTest.keyClick(window, Qt.Key.Key_U)
            self.assertIsNone(window.tag_filter)
            self.assertEqual(len(titles()), 3)

            # From a filter of several tags, a hotkey narrows to its one tag.
            window.tag_filter = {work.id, home.id}
            window.refresh()
            QTest.keyClick(window, Qt.Key.Key_W)
            self.assertEqual(window.tag_filter, {work.id})

            # Not a hotkey: with Cmd/Ctrl held, an unassigned key, or while
            # typing in a field.
            QTest.keyClick(window, Qt.Key.Key_2, Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(window, Qt.Key.Key_X)
            with patch("spoonfeed.native.QApplication.focusWidget", return_value=window.as_of_input):
                QTest.keyClick(window.as_of_input, Qt.Key.Key_2)
            self.assertEqual(window.tag_filter, {work.id})

            # A deleted tag's key stops working.
            QTest.keyClick(window, Qt.Key.Key_W)
            self.assertIsNone(window.tag_filter)
            window.store.delete_tag(work.id)
            window.refresh()
            self.assertEqual(window.tag_hotkeys, {"2": home.id, "U": None})
            QTest.keyClick(window, Qt.Key.Key_W)
            self.assertIsNone(window.tag_filter)
            self.assertEqual(len(titles()), 3)

    def test_tags_are_dragged_into_order_in_the_tags_dialog(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            for name in ("Work", "Home", "Garden"):
                window.store.create_tag(name)
            window.store.set_tag_hotkey(window.store.list_tags()[2].id, "w")
            dialog = TagsDialog(window, window.store, {None, window.store.list_tags()[0].id})
            dialog.show()
            self.addCleanup(dialog.close)

            def listed() -> list[str]:
                return [dialog.tag_list.item(index).text() for index in range(dialog.tag_list.count())]

            def stored() -> list[str]:
                return [tag.name for tag in window.store.list_tags()]

            def drag(from_row: int, to_row: int) -> None:
                # What the list does when a row is dropped between two others.
                self.assertTrue(dialog.tag_list.model().moveRow(QModelIndex(), from_row, QModelIndex(), to_row))
                QApplication.processEvents()

            self.assertEqual(listed(), ["Untagged", "Garden", "Home", "Work   [W]"])
            # Tags land between rows, never on one, and "Untagged" stays put.
            for index in range(dialog.tag_list.count()):
                flags = dialog.tag_list.item(index).flags()
                self.assertFalse(flags & Qt.ItemFlag.ItemIsDropEnabled)
                self.assertEqual(bool(flags & Qt.ItemFlag.ItemIsDragEnabled), index != 0)

            drag(3, 1)
            self.assertEqual(listed(), ["Untagged", "Work   [W]", "Garden", "Home"])
            self.assertEqual(stored(), ["Work", "Garden", "Home"])
            # Dropped above "Untagged", a tag becomes the first after it.
            drag(3, 0)
            self.assertEqual(listed(), ["Untagged", "Home", "Work   [W]", "Garden"])
            self.assertEqual(stored(), ["Home", "Work", "Garden"])
            # Ticks, hotkeys and the choice of shown tags travel with the rows.
            self.assertEqual(dialog.shown_tag_ids(), {None, window.store.list_tags()[2].id})
            dialog.tag_list.setCurrentRow(2)
            self.assertEqual(dialog.hotkey_input.text(), "W")

            # The order is the one used everywhere tags are listed.
            dialog.close()
            window.store.create_task("Tagged")
            window.tag_filter = None
            window.refresh()
            menu = self._visible_rows(window)[0].findChild(QToolButton, "task-tag").menu()
            self.assertEqual([action.text() for action in menu.actions()[:4]], ["Untagged", "Home", "Work", "Garden"])
            reopened = TagsDialog(window, window.store)
            self.assertEqual(
                [reopened.tag_list.item(index).text() for index in range(reopened.tag_list.count())],
                ["Untagged", "Home", "Work   [W]", "Garden"],
            )

    def test_long_tag_names_do_not_bring_back_sideways_scrolling(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            tag = window.store.create_tag("A tag with a name far longer than any tag ought to have")
            window.store.create_task("A task name that goes on and on " * 40, tag_id=tag.id)
            window.refresh()
            window.resize(window.minimumSizeHint().expandedTo(window.minimumSize()))
            window.show()
            QApplication.processEvents()

            row = self._visible_rows(window)[0]
            tag_button = row.findChild(QToolButton, "task-tag")
            self.assertTrue(tag_button.text().endswith("…"))
            self.assertLessEqual(
                tag_button.fontMetrics().horizontalAdvance(tag_button.text()), TAG_LABEL_MAXIMUM_WIDTH
            )
            self.assertIn(tag.name, tag_button.toolTip())
            self.assertEqual(window.task_scroll.horizontalScrollBar().maximum(), 0)
            for child_widget in row.findChildren(QWidget):
                if child_widget.parent() is row:
                    self.assertLessEqual(child_widget.geometry().right(), row.width())

    def test_task_star_toggles_from_outline_to_yellow_fill(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            task = window.store.create_task("Star me")
            window.refresh()

            star = window.task_container.findChild(QToolButton, "task-star")
            self.assertIsNotNone(star)
            self.assertEqual(star.text(), "☆")  # type: ignore[union-attr]
            star.click()  # type: ignore[union-attr]
            self.application.processEvents()

            filled_stars = window.task_container.findChildren(QToolButton, "task-star")
            self.assertTrue(window.store.is_starred(task.id))
            self.assertEqual(filled_stars[-1].text(), "★")
            self.assertTrue(window.star_reset_timer.isActive())
            window.close()

    def test_low_energy_dialog_defaults_and_task_row_tint(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            low_dialog = TaskDialog(window, low_energy=True)
            self.assertTrue(low_dialog.low_energy_input.isChecked())

            task = window.store.create_task("Gentle task", low_energy=True)
            edit_dialog = TaskDialog(window, task)
            self.assertTrue(edit_dialog.low_energy_input.isChecked())
            window.refresh()

            rows = [
                window.task_layout.itemAt(index).widget()
                for index in range(window.task_layout.count())
            ]
            low_row = next(row for row in rows if isinstance(row, TaskRow))
            self.assertEqual(low_row.objectName(), "low-energy-task")
            self.assertTrue(low_row.autoFillBackground())
            self.assertNotEqual(
                low_row.palette().color(QPalette.ColorRole.Window),
                window.palette().color(QPalette.ColorRole.Window),
            )
            window.close()

    def test_energy_switch_and_hotkeys_filter_or_clear_the_home_view(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            low = window.store.create_task("Easy", low_energy=True)
            other = window.store.create_task("Demanding")
            window.show()

            QTest.keyClick(window, Qt.Key.Key_H)
            self.application.processEvents()
            self.assertFalse(window.energy_filter)
            self.assertTrue(window.energy_filter_buttons[False].isChecked())
            self.assertEqual(
                [row.task.id for row in self._visible_rows(window)],
                [other.id],
            )

            QTest.keyClick(window, Qt.Key.Key_H)
            self.application.processEvents()
            self.assertIsNone(window.energy_filter)
            self.assertTrue(window.energy_filter_buttons[None].isChecked())

            QTest.keyClick(window, Qt.Key.Key_L)
            self.application.processEvents()
            self.assertTrue(window.energy_filter)
            self.assertEqual([row.task.id for row in self._visible_rows(window)], [low.id])

            calls: list[bool] = []
            window.open_create = lambda parent_task=None, *, low_energy=False: calls.append(low_energy)  # type: ignore[method-assign]
            QTest.keyClick(window, Qt.Key.Key_M)
            self.application.processEvents()
            self.assertEqual(calls, [True])
            window.close()

    def test_repeating_delete_controls_target_an_occurrence_or_the_full_series(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            now = utc_now()
            series = window.store.create_task(
                "Recurring",
                repeat_interval_seconds=3_600,
                repeat_start_at=now - timedelta(hours=2),
                created_at=now - timedelta(hours=3),
            )
            occurrence = window.store.list_visible(now)[0]
            window.shift_held = True
            window.refresh()
            row_buttons = [
                button.text()
                for row in self._visible_rows(window)
                for button in row.findChildren(QPushButton)
            ]
            self.assertIn("Delete occurrence", row_buttons)

            edit_dialog = TaskDialog(window, occurrence)
            delete_series = edit_dialog.findChild(QPushButton, "delete-series")
            self.assertIsNotNone(delete_series)
            self.assertEqual(delete_series.text(), "Delete entire series")  # type: ignore[union-attr]

            window.close_task(occurrence)
            self.assertTrue(window.store.get_task(series.id).is_active)
            self.assertEqual(
                [task.occurrence_at for task in window.store.list_visible(utc_now())],
                [occurrence.occurrence_at + timedelta(hours=1)],
            )

            class DeleteSeriesDialog:
                delete_series_requested = True

                @staticmethod
                def exec() -> QDialog.DialogCode:
                    return QDialog.DialogCode.Accepted

            next_occurrence = window.store.list_visible(utc_now())[0]
            with patch("spoonfeed.native.TaskDialog", return_value=DeleteSeriesDialog()):
                window.open_edit(next_occurrence)
            self.assertFalse(window.store.get_task(series.id).is_active)
            window.close()

    def test_shift_changes_add_subtask_to_a_preselected_successor_action(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            task = window.store.create_task("First")
            window.refresh()
            normal_buttons = [
                button.text()
                for row in self._visible_rows(window)
                for button in row.findChildren(QPushButton)
            ]
            self.assertIn("Add subtask", normal_buttons)

            calls: list[Task] = []
            window.open_create_successor = lambda predecessor: calls.append(predecessor)  # type: ignore[method-assign]
            window.shift_held = True
            window.refresh()
            successor_button = next(
                button
                for row in self._visible_rows(window)
                for button in row.findChildren(QPushButton)
                if button.text() == "Add successor"
            )
            successor_button.click()
            self.assertEqual(calls, [task])

            dialog = TaskDialog(
                window,
                predecessor_choices=[task],
                selected_predecessor_id=task.id,
            )
            self.assertEqual(dialog.predecessor_input.currentData(), task.id)
            window.close()

    @staticmethod
    def _visible_rows(window: SpoonfeedWindow) -> list[TaskRow]:
        """Read just the current layout, avoiding Qt widgets pending deletion."""
        return [
            row
            for index in range(window.task_layout.count())
            if isinstance(row := window.task_layout.itemAt(index).widget(), TaskRow)
        ]

    def _row_button(self, window: SpoonfeedWindow, task_id: int, object_name: str) -> QPushButton:
        """Find one of a visible task row's buttons by its object name."""
        row = next(row for row in self._visible_rows(window) if row.task.id == task_id)
        button = row.findChild(QPushButton, object_name)
        self.assertIsNotNone(button)
        return button

    def test_window_arms_refresh_for_a_deferred_task(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            window.store.create_task("Later", defer_at=utc_now() + timedelta(minutes=1))
            window.refresh()

            self.assertTrue(window.refresh_timer.isActive())
            window.close()

    def test_default_view_tracks_now_instead_of_window_open_time(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            # A task created after the window's initial picker value must still
            # display while the default live-now view is active.
            window.as_of_input.setDateTime(window.as_of_input.dateTime().addSecs(-60))
            window.viewing_now = True
            window.store.create_task("Created later", created_at=utc_now())
            window.refresh()

            self.assertEqual(window.task_layout.count(), 1)
            window.close()

    def test_rescheduled_overdue_task_can_be_deferred_from_the_dialog(self) -> None:
        """Exercise the full edit-then-defer flow with a closed child's old due date."""
        with TemporaryDirectory() as directory:
            now = utc_now().replace(microsecond=0)
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            old_due = now - timedelta(days=1)
            task = window.store.create_task(
                "Reschedule me", created_at=now - timedelta(days=2), due_at=old_due,
            )
            child = window.store.create_task(
                "Finished child", parent_id=task.id,
                created_at=task.created_at, due_at=old_due,
            )
            window.store.complete_task(child.id, old_due - timedelta(hours=1))
            dialog = TaskDialog(window, task)
            new_due = now + timedelta(days=1)
            dialog.due_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(new_due.timestamp())))
            with (
                patch("spoonfeed.native.TaskDialog", return_value=dialog),
                patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted),
                patch("spoonfeed.native.QMessageBox.warning") as warning,
            ):
                window.open_edit(task)
                warning.assert_not_called()
            self.assertEqual(window.store.get_task(task.id).due_at, new_due)

            until = now + timedelta(hours=1)
            dialog = TaskDialog(window, window.store.get_task(task.id))
            dialog.defer_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(until.timestamp())))
            with (
                patch("spoonfeed.native.TaskDialog", return_value=dialog),
                patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted),
                patch("spoonfeed.native.QMessageBox.warning") as warning,
            ):
                window.open_edit(window.store.get_task(task.id))
                warning.assert_not_called()

            deferred = window.store.get_task(task.id)
            self.assertEqual(deferred.defer_at, until)
            self.assertEqual(deferred.due_at, new_due)
            self.assertNotIn(task.id, [row.task.id for row in self._visible_rows(window)])
            window.close()

    def test_dialog_explains_a_defer_blocked_by_an_active_related_deadline(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            task = window.store.create_task("Parent")
            window.store.create_task(
                "Active child", parent_id=task.id, due_at=utc_now() + timedelta(minutes=30),
            )
            window.refresh()
            dialog = TaskDialog(window, task)
            dialog.defer_input.setDateTime(QDateTime.currentDateTime().addSecs(3_600))

            with (
                patch("spoonfeed.native.TaskDialog", return_value=dialog),
                patch.object(dialog, "exec", return_value=QDialog.DialogCode.Accepted),
                patch("spoonfeed.native.QMessageBox.warning") as warning,
            ):
                window.open_edit(task)

            warning.assert_called_once_with(
                window, "Could not save task", "Cannot defer a task until or past an affected due date",
            )
            self.assertEqual(window.store.get_task(task.id), task)
            window.close()

    def test_rows_no_longer_offer_defer_buttons(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            window.store.create_task("Plain")
            window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=now - timedelta(minutes=5),
                created_at=now - timedelta(hours=1),
            )
            labels = set()
            for shift_held in (False, True):
                window.shift_held = shift_held
                window.refresh()
                labels.update(
                    button.text() for row in self._visible_rows(window) for button in row.findChildren(QPushButton)
                )

            self.assertEqual(
                labels,
                {"Complete", "Delete", "Delete occurrence", "Already done", "Won't do", "Add subtask", "Add successor"},
            )

    def test_already_done_checks_off_quietly_and_records_the_button(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            quiet = window.store.create_task("Did it yesterday")
            loud = window.store.create_task("Doing it now")
            window.refresh()

            with patch.object(window, "play_check_off_sound") as sound:
                self._row_button(window, quiet.id, "task-dismiss").click()
                sound.assert_not_called()
                # No check-off sound also means no calming-image offer.
                self.assertIsNone(window.last_check_off_at)
                self._row_button(window, loud.id, "task-close").click()
                sound.assert_called_once_with()

            closed_quietly = window.store.get_task(quiet.id)
            self.assertIsNotNone(closed_quietly.completed_at)
            self.assertIsNone(closed_quietly.deleted_at)
            self.assertTrue(closed_quietly.already_done)
            self.assertFalse(window.store.get_task(loud.id).already_done)
            self.assertEqual(self._visible_rows(window), [])
            # Both count as checked off in the history window.
            history = window.store.list_completed_since(previous_local_midnight())
            self.assertEqual({task.id for task in history}, {quiet.id, loud.id})

    def test_wont_do_closes_like_delete_and_is_labelled_in_recently_closed(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            skipped = window.store.create_task("Skip this")
            waiting = window.store.create_task("Waits for the skipped task", predecessor_id=skipped.id)
            removed = window.store.create_task("Remove this")
            window.shift_held = True
            window.refresh()
            self.assertEqual(self._row_button(window, skipped.id, "task-dismiss").text(), "Won't do")

            with patch.object(window, "play_check_off_sound") as sound:
                self._row_button(window, skipped.id, "task-dismiss").click()
                self._row_button(window, removed.id, "task-close").click()
                sound.assert_not_called()

            stored = window.store.get_task(skipped.id)
            self.assertTrue(stored.wont_do)
            self.assertIsNotNone(stored.deleted_at)
            self.assertIsNone(stored.completed_at)
            self.assertFalse(window.store.get_task(removed.id).wont_do)
            # Like a deletion, it releases the task that was waiting on it and
            # stays out of the checked-off history.
            self.assertEqual([row.task.id for row in self._visible_rows(window)], [waiting.id])
            self.assertEqual(window.store.list_completed_since(previous_local_midnight()), [])

            window.shift_held = False
            window.show_recent_input.setChecked(True)
            statuses = {
                row.task.id: row.findChild(QLabel, "task-status").text()
                for row in self._visible_rows(window)
                if not row.task.is_active
            }
            self.assertEqual(statuses, {skipped.id: "won't do", removed.id: "deleted"})

    def test_already_done_and_wont_do_act_on_one_repeating_occurrence(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            start = now - timedelta(hours=2, minutes=5)
            series = window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start,
            )
            window.refresh()

            self._row_button(window, series.id, "task-dismiss").click()
            window.shift_held = True
            window.refresh()
            self._row_button(window, series.id, "task-dismiss").click()
            window.shift_held = False
            window.refresh()

            self.assertTrue(window.store.get_task(series.id).is_active)
            self.assertEqual(
                [row.task.occurrence_at for row in self._visible_rows(window)], [start + timedelta(hours=2)]
            )
            done = window.store.list_completed_since(start)
            self.assertEqual([(task.occurrence_at, task.already_done) for task in done], [(start, True)])
            closed = [
                task
                for task in window.store.list_visible(utc_now(), recent_closed_since=start)
                if not task.is_active
            ]
            self.assertEqual(
                [(task.occurrence_at, task.wont_do) for task in closed], [(start + timedelta(hours=1), True)]
            )

    def test_closing_a_parent_with_open_subtasks_is_explained(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            parent = window.store.create_task("Parent")
            window.store.create_task("Open child", parent_id=parent.id)
            window.refresh()

            for button_name in ("task-close", "task-dismiss"):
                with patch("spoonfeed.native.QMessageBox.warning") as warning:
                    self._row_button(window, parent.id, button_name).click()
                warning.assert_called_once_with(
                    window, "Could not close task", "A parent cannot be closed until all subtasks are closed",
                )
            self.assertTrue(window.store.get_task(parent.id).is_active)

    def test_row_buttons_keep_their_size_and_place_when_shift_is_held(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            now = utc_now()
            window.store.create_task("Plain")
            window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=now - timedelta(minutes=5),
                created_at=now - timedelta(hours=1),
            )
            window.resize(1_000, 500)
            window.show()

            def button_geometry() -> list[tuple[str, int, int]]:
                window.refresh()
                QApplication.processEvents()
                return [
                    (button.objectName(), button.x(), button.width())
                    for row in self._visible_rows(window)
                    for button in row.findChildren(QPushButton)
                ]

            window.shift_held = False
            without_shift = button_geometry()
            window.shift_held = True
            with_shift = button_geometry()

            self.assertEqual(len(without_shift), 5)
            self.assertEqual(without_shift, with_shift)
            # Fixed widths are only correct if neither label is cut off.
            for row in self._visible_rows(window):
                for button in row.findChildren(QPushButton):
                    self.assertGreaterEqual(button.width(), button.sizeHint().width())

    def _shown_window_with_tasks(self, directory: str, titles: list[tuple[str, object]]) -> SpoonfeedWindow:
        """A visible window whose tasks are ``(title, parent title or None)``, laid out."""
        window = SpoonfeedWindow(Path(directory) / "tasks.db")
        self.addCleanup(window.close)
        created = utc_now() - timedelta(hours=1)
        ids: dict[object, int] = {}
        for order, (title, parent) in enumerate(titles):
            ids[title] = window.store.create_task(
                title, created_at=created + timedelta(seconds=order), parent_id=ids.get(parent)
            ).id
        window.resize(900, 700)
        window.show()
        window.refresh()
        QApplication.processEvents()
        return window

    def _drag_row(
        self, window: SpoonfeedWindow, title: str, drop_y: int, mime_type: str = TASK_DRAG_MIME_TYPE
    ) -> dict[str, object]:
        """Drag the row with this title by its name and drop it at ``drop_y``.

        The mouse press and movement are real events. The drag itself, which
        Qt would run until a real mouse button is released, is replaced by
        one that sends the list the events a drop at ``drop_y`` produces.
        """
        seen: dict[str, object] = {}
        container = window.task_container

        class FakeDrag:
            def __init__(self, _parent: object) -> None:
                self.mime_data = QMimeData()

            def setMimeData(self, mime_data: QMimeData) -> None:  # noqa: N802 (Qt naming convention)
                seen["offered"] = mime_data.hasFormat(TASK_DRAG_MIME_TYPE)
                self.mime_data = QMimeData()
                self.mime_data.setData(mime_type, b"")

            def setPixmap(self, pixmap: QPixmap) -> None:  # noqa: N802
                seen["pixmap_width"] = pixmap.width()

            def setHotSpot(self, _point: QPoint) -> None:  # noqa: N802
                pass

            def exec(self, action: Qt.DropAction) -> Qt.DropAction:
                position = QPoint(60, drop_y)
                arguments = (
                    Qt.DropAction.MoveAction,
                    self.mime_data,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
                QApplication.sendEvent(container, QDragEnterEvent(position, *arguments))
                move = QDragMoveEvent(position, *arguments)
                QApplication.sendEvent(container, move)
                seen["move_accepted"] = move.isAccepted()
                seen["line_shown"] = window.drop_line.isVisible()
                seen["line_y"] = window.drop_line.geometry().top()
                seen["line_left"] = window.drop_line.geometry().left()
                # A refresh asked for in the middle of the drag has to wait.
                rows_before = window._task_rows()
                window.refresh()
                seen["rows_kept_during_drag"] = window._task_rows() == rows_before
                if move.isAccepted():
                    QApplication.sendEvent(container, QDropEvent(QPointF(position), *arguments))
                return action

        row = next(row for row in window._task_rows() if row.task.title == title)
        label = row.findChild(QLabel, "task-title")

        def mouse(kind: QEvent.Type, at: QPoint, button: Qt.MouseButton) -> None:
            event = QMouseEvent(
                kind,
                QPointF(at),
                QPointF(label.mapToGlobal(at)),
                button,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            QApplication.sendEvent(label, event)

        with patch("spoonfeed.native.QDrag", FakeDrag):
            mouse(QEvent.Type.MouseButtonPress, QPoint(5, 5), Qt.MouseButton.LeftButton)
            # A wobble of the hand is not a drag yet.
            mouse(QEvent.Type.MouseMove, QPoint(6, 6), Qt.MouseButton.NoButton)
            seen["started_early"] = window.dragged_task is not None or "offered" in seen
            mouse(QEvent.Type.MouseMove, QPoint(5, 60), Qt.MouseButton.NoButton)
        QApplication.processEvents()
        return seen

    @staticmethod
    def _row_tops(window: SpoonfeedWindow) -> dict[str, int]:
        return {row.task.title: row.geometry().top() for row in window._task_rows()}

    @staticmethod
    def _row_bottoms(window: SpoonfeedWindow) -> dict[str, int]:
        return {row.task.title: row.geometry().bottom() for row in window._task_rows()}

    def _listed(self, window: SpoonfeedWindow) -> list[str]:
        return [("  " * row.task.depth) + row.task.title for row in window._task_rows()]

    def test_dragging_a_task_row_moves_it_among_the_top_level_tasks(self) -> None:
        with TemporaryDirectory() as directory:
            window = self._shown_window_with_tasks(directory, [("A", None), ("B", None), ("C", None)])
            self.assertEqual(self._listed(window), ["A", "B", "C"])

            # Dropped below the last row: A goes to the end.
            seen = self._drag_row(window, "A", self._row_bottoms(window)["C"] - 2)
            self.assertEqual(self._listed(window), ["B", "C", "A"])
            self.assertFalse(seen["started_early"])
            self.assertTrue(seen["offered"])
            self.assertTrue(seen["move_accepted"])
            self.assertTrue(seen["line_shown"])
            self.assertTrue(seen["rows_kept_during_drag"])
            self.assertGreater(seen["pixmap_width"], 100)  # The row itself follows the mouse.
            # Nothing is left over from the drag.
            self.assertIsNone(window.dragged_task)
            self.assertFalse(window.drop_line.isVisible())

            # Dropped on the upper half of a row: placed before it. The line
            # was drawn in the gap just above that row.
            tops = self._row_tops(window)
            seen = self._drag_row(window, "A", tops["C"] + 3)
            self.assertEqual(self._listed(window), ["B", "A", "C"])
            self.assertTrue(tops["C"] - 8 <= seen["line_y"] < tops["C"])  # type: ignore[operator]

            # Dropped where it already is: nothing changes, and nothing is
            # added to the undo history.
            undo_steps = len(window.store._undo_stack)
            self._drag_row(window, "A", self._row_tops(window)["A"] + 3)
            self.assertEqual(self._listed(window), ["B", "A", "C"])
            self.assertEqual(len(window.store._undo_stack), undo_steps)

            # A move is undone like any other change.
            QTest.keyClick(window, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(self._listed(window), ["B", "C", "A"])

    def test_dragging_keeps_a_task_under_its_parent(self) -> None:
        with TemporaryDirectory() as directory:
            window = self._shown_window_with_tasks(
                directory,
                [("A", None), ("A1", "A"), ("A2", "A"), ("A3", "A"), ("B", None), ("B1", "B"), ("C", None)],
            )
            self.assertEqual(self._listed(window), ["A", "  A1", "  A2", "  A3", "B", "  B1", "C"])

            # A subtask dropped far outside its parent goes to the end of its
            # parent's subtasks, and the line shows that place, indented.
            bottoms = self._row_bottoms(window)
            seen = self._drag_row(window, "A1", bottoms["C"] - 2)
            self.assertEqual(self._listed(window), ["A", "  A2", "  A3", "  A1", "B", "  B1", "C"])
            self.assertTrue(bottoms["A3"] <= seen["line_y"] <= bottoms["A3"] + 8)  # type: ignore[operator]
            self.assertGreaterEqual(seen["line_left"], window._task_rows()[0].geometry().left() + 24)  # type: ignore[operator]
            # ...and dropped above everything, to the start of them.
            self._drag_row(window, "A1", 0)
            self.assertEqual(self._listed(window), ["A", "  A1", "  A2", "  A3", "B", "  B1", "C"])
            self._drag_row(window, "A3", self._row_tops(window)["A2"] + 3)
            self.assertEqual(self._listed(window), ["A", "  A1", "  A3", "  A2", "B", "  B1", "C"])

            # A parent takes its subtasks along. Dropped among another task's
            # subtasks, it lands after that task and all of them.
            self._drag_row(window, "A", self._row_tops(window)["B1"] + 3)
            self.assertEqual(self._listed(window), ["B", "  B1", "A", "  A1", "  A3", "  A2", "C"])
            self._drag_row(window, "C", self._row_tops(window)["A3"] + 3)
            self.assertEqual(self._listed(window), ["B", "  B1", "A", "  A1", "  A3", "  A2", "C"])
            self._drag_row(window, "C", self._row_tops(window)["A"] + 3)
            self.assertEqual(self._listed(window), ["B", "  B1", "C", "A", "  A1", "  A3", "  A2"])

            # An only child has nowhere to go: the drop is refused.
            seen = self._drag_row(window, "B1", self._row_tops(window)["A"] + 3)
            self.assertFalse(seen["move_accepted"])
            self.assertFalse(seen["line_shown"])
            self.assertEqual(self._listed(window), ["B", "  B1", "C", "A", "  A1", "  A3", "  A2"])

    def test_only_open_task_rows_can_be_dragged_and_only_task_rows_dropped(self) -> None:
        with TemporaryDirectory() as directory:
            window = self._shown_window_with_tasks(directory, [("A", None), ("B", None), ("Done", None)])
            done = next(row.task for row in window._task_rows() if row.task.title == "Done")
            window.store.complete_task(done.id)
            window.show_recent_input.setChecked(True)
            window.refresh()
            QApplication.processEvents()
            self.assertEqual(self._listed(window), ["A", "B", "Done"])

            # A closed row does not start a drag at all.
            seen = self._drag_row(window, "Done", 0)
            self.assertNotIn("offered", seen)
            self.assertEqual(self._listed(window), ["A", "B", "Done"])
            # Open tasks are not placed after closed ones: the end is after B.
            seen = self._drag_row(window, "A", self._row_bottoms(window)["Done"] - 2)
            self.assertEqual(self._listed(window), ["B", "A", "Done"])
            self.assertLess(seen["line_y"], self._row_tops(window)["Done"])  # type: ignore[operator]

            # Something else dragged over the list (text, a file) is refused.
            seen = self._drag_row(window, "A", 0, mime_type="text/plain")
            self.assertFalse(seen["move_accepted"])
            self.assertEqual(self._listed(window), ["B", "A", "Done"])

            # A click or double-click on a row is still not a drag.
            row = window._task_rows()[0]
            with patch.object(window, "start_task_drag") as start, patch.object(window, "open_edit") as edit:
                row.on_start_drag = start
                row.on_edit = edit
                label = row.findChild(QLabel, "task-title")
                QTest.mouseClick(label, Qt.MouseButton.LeftButton)
                QTest.mouseDClick(label, Qt.MouseButton.LeftButton)
            start.assert_not_called()
            edit.assert_called_once()

    def test_repeating_rows_say_just_repeats_in_a_colour_that_suits_the_theme(self) -> None:
        def dark_palette() -> QPalette:
            palette = QPalette()
            palette.setColor(QPalette.ColorRole.Window, QColor(30, 30, 30))
            palette.setColor(QPalette.ColorRole.WindowText, QColor(230, 230, 230))
            palette.setColor(QPalette.ColorRole.Mid, QColor(60, 60, 60))
            return palette

        light = QPalette()
        light.setColor(QPalette.ColorRole.Window, QColor(240, 240, 240))
        light.setColor(QPalette.ColorRole.WindowText, QColor(0, 0, 0))
        # Light theme: unchanged. Dark theme: clearly lighter than the mid
        # grey it used to be, yet still quieter than ordinary text.
        self.assertEqual(quiet_text_style(light), "color: palette(mid);")
        dark_style = quiet_text_style(dark_palette())
        colour = QColor(dark_style.removeprefix("color: ").removesuffix(";"))
        self.assertTrue(colour.isValid())
        self.assertGreater(colour.lightness(), 140)
        self.assertLess(colour.lightness(), 230)

        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            start = utc_now().replace(microsecond=0) - timedelta(minutes=5)
            window.store.create_task(
                "Recurring", repeat_interval_seconds=3_600, repeat_start_at=start, created_at=start
            )
            window.refresh()
            label = self._visible_rows(window)[0].findChild(QLabel, "task-repeats")
            self.assertEqual(label.text(), "repeats")
            # The time is no longer on the row, so the tooltip carries it.
            self.assertIn(start.astimezone().strftime("%Y-%m-%d %H:%M"), label.toolTip())
            self.assertEqual(label.styleSheet(), quiet_text_style(window.palette()))

            # In a dark theme the row picks the lighter colour.
            original = QApplication.palette()
            self.addCleanup(QApplication.setPalette, original)
            QApplication.setPalette(dark_palette())
            window.refresh()
            label = self._visible_rows(window)[0].findChild(QLabel, "task-repeats")
            self.assertEqual(label.styleSheet(), dark_style)

    def test_long_task_names_are_cut_short_instead_of_scrolling_sideways(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            long_name = "A task name that goes on and on " * 40
            first = window.store.create_task(long_name)
            window.store.create_task("Short", predecessor_id=first.id)
            child = window.store.create_task(long_name + "child", parent_id=first.id, notes="Has notes")
            window.store.complete_task(child.id)
            window.show_successors_input.setChecked(True)
            window.show_recent_input.setChecked(True)
            window.resize(window.minimumSizeHint().expandedTo(window.minimumSize()))
            window.show()
            QApplication.processEvents()

            viewport_width = window.task_scroll.viewport().width()
            self.assertEqual(window.task_scroll.horizontalScrollBar().maximum(), 0)
            self.assertEqual(window.task_container.width(), viewport_width)
            rows = self._visible_rows(window)
            self.assertEqual(len(rows), 3)
            for row in rows:
                self.assertLessEqual(row.width(), viewport_width)
                # Nothing in the row is pushed out past its right edge.
                for child_widget in row.findChildren(QWidget):
                    self.assertLessEqual(child_widget.geometry().right(), row.width())
            title = rows[0].findChild(ElidedLabel, "task-title")
            self.assertEqual(title.text(), long_name.strip())
            self.assertEqual(title.toolTip(), long_name.strip())
            self.assertLess(title.width(), title.sizeHint().width())
            shown = title.fontMetrics().elidedText(title.text(), Qt.TextElideMode.ElideRight, title.contentsRect().width())
            self.assertTrue(shown.endswith("…"))
            # The buttons keep their full width; only text gives way.
            for button in rows[0].findChildren(QPushButton):
                self.assertGreaterEqual(button.width(), button.sizeHint().width())

    def test_deep_nesting_cannot_make_the_list_scroll_sideways(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            # Each level indents its row further, until a row needs more room
            # than the window has. The list must still not gain a sideways
            # scroll range; the deepest rows are cut off at the right instead.
            parent_id = None
            for level in range(60):
                parent_id = window.store.create_task(f"Level {level}", parent_id=parent_id).id
            window.refresh()
            window.resize(window.minimumSizeHint().expandedTo(window.minimumSize()))
            window.show()
            QApplication.processEvents()

            viewport_width = window.task_scroll.viewport().width()
            deepest = self._visible_rows(window)[-1]
            self.assertGreater(deepest.minimumSizeHint().width(), viewport_width)
            self.assertEqual(window.task_scroll.horizontalScrollBar().maximum(), 0)
            self.assertEqual(window.task_container.width(), viewport_width)

    def test_history_window_cuts_long_names_short_too(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            self.addCleanup(window.close)
            task = window.store.create_task("A finished task with a very long name " * 40)
            window.store.complete_task(task.id)
            history = CompletedHistoryWindow(window.store)
            history.resize(600, 320)
            history.show()
            QApplication.processEvents()

            self.assertEqual(history.task_scroll.horizontalScrollBar().maximum(), 0)
            self.assertEqual(history.task_container.width(), history.task_scroll.viewport().width())
            history.close()

    def test_show_successors_marks_both_ends_of_a_dependency(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            first = window.store.create_task("First")
            window.store.create_task("Second", predecessor_id=first.id)

            window.show_successors_input.setChecked(True)
            indicators = [
                label.text()
                for label in window.task_container.findChildren(QLabel, "dependency-indicator")
            ]

            self.assertIn("after: First", indicators)
            self.assertIn("unlocks: Second", indicators)
            window.close()

    def test_show_successors_marks_repeating_occurrences_as_a_chain(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            now = utc_now()
            window.store.create_task(
                "Recurring",
                repeat_interval_seconds=3_600,
                repeat_start_at=now - timedelta(hours=2),
                created_at=now - timedelta(hours=3),
            )

            window.show_successors_input.setChecked(True)
            indicators = [
                label.text()
                for label in window.task_container.findChildren(QLabel, "dependency-indicator")
            ]

            self.assertTrue(any(text.startswith("after: previous occurrence") for text in indicators))
            window.close()

    def test_relationship_dropdown_candidates_are_limited_to_currently_visible_tasks(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            visible = window.store.create_task("Visible")
            hidden = window.store.create_task("Deferred", defer_at=utc_now() + timedelta(hours=1))
            window.store.create_task("Blocked", predecessor_id=visible.id)

            visible_ids = window._visible_relationship_task_ids()
            parent_ids = {task.id for task in window.store.list_parent_candidates() if task.id in visible_ids}
            predecessor_ids = {task.id for task in window.store.list_predecessor_candidates() if task.id in visible_ids}

            self.assertEqual(parent_ids, {visible.id})
            self.assertEqual(predecessor_ids, {visible.id})
            self.assertNotIn(hidden.id, visible_ids)
            window.close()

    def test_completed_history_window_defaults_to_previous_midnight_and_excludes_deleted(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            completed = window.store.create_task("Checked off")
            deleted = window.store.create_task("Deleted")
            window.store.complete_task(completed.id)
            window.store.delete_task(deleted.id)

            window.open_completed_history()
            history = window.completed_history_window

            self.assertIsNotNone(history)
            self.assertEqual(
                history.since_input.dateTime().toSecsSinceEpoch(),  # type: ignore[union-attr]
                int(previous_local_midnight().timestamp()),
            )
            labels = [label.text() for label in history.task_container.findChildren(QLabel)]  # type: ignore[union-attr]
            self.assertIn("Checked off", labels)
            self.assertNotIn("Deleted", labels)
            history.close()  # type: ignore[union-attr]
            window.close()

    def test_t_hotkey_opens_completed_history(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            window.show()
            calls: list[str] = []
            window.open_completed_history = lambda: calls.append("opened")  # type: ignore[method-assign]

            QTest.keyClick(window, Qt.Key.Key_T)
            self.application.processEvents()

            self.assertEqual(calls, ["opened"])
            window.close()

    def test_escape_closes_completed_history_window(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            window.open_completed_history()
            history = window.completed_history_window
            self.assertIsNotNone(history)

            QTest.keyClick(history, Qt.Key.Key_Escape)  # type: ignore[arg-type]
            self.application.processEvents()

            self.assertIsNone(window.completed_history_window)
            window.close()

    def test_calming_image_offer_expires_after_one_minute_and_is_once(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            window.last_check_off_at = utc_now() - timedelta(seconds=59)
            self.assertTrue(window._can_offer_completed_image())

            window.image_prompt_used = True
            self.assertFalse(window._can_offer_completed_image())
            window.image_prompt_used = False
            window.last_check_off_at = utc_now() - timedelta(minutes=2)
            self.assertFalse(window._can_offer_completed_image())
            window.close()

    def test_calming_image_shortcut_works_after_checkoff_with_picker_focus(self) -> None:
        with TemporaryDirectory() as directory:
            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            task = window.store.create_task("Completed task")
            window.show()
            window.close_task(task)
            calls: list[str] = []
            # The app-level key handler looks up this method when activated, so
            # this verifies dispatch without opening a real modal dialog.
            window.offer_completed_image = lambda: calls.append("offered")  # type: ignore[method-assign]
            window.as_of_input.setFocus()

            QTest.keyClick(window.as_of_input, Qt.Key.Key_D)
            self.application.processEvents()

            self.assertEqual(calls, ["offered"])
            window.close()

    def test_dismissed_image_does_not_block_the_next_completion_offer(self) -> None:
        """Regression test for the two-checkoff image flow described by the user."""
        with TemporaryDirectory() as directory:
            image_directory = Path(directory) / ".images"
            image_directory.mkdir()
            image_path = image_directory / "calm.png"
            image = QPixmap(2, 2)
            image.fill(Qt.GlobalColor.blue)
            self.assertTrue(image.save(str(image_path)))

            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            with (
                patch("spoonfeed.native.CALMING_IMAGE_DIRECTORY", image_directory),
                patch("spoonfeed.native.random.random", return_value=0.0),
            ):
                window.show_random_calming_image()
            viewer = window.calming_image_window
            self.assertIsNotNone(viewer)
            viewer.close()  # type: ignore[union-attr]
            self.application.processEvents()
            self.assertIsNone(window.calming_image_window)

            # A fresh check-off must restore the normal D prompt eligibility.
            window.last_check_off_at = utc_now()
            window.image_prompt_used = False
            calls: list[str] = []
            window.offer_completed_image = lambda: calls.append("offered")  # type: ignore[method-assign]
            window.as_of_input.setFocus()
            QTest.keyClick(window.as_of_input, Qt.Key.Key_D)
            self.application.processEvents()
            self.assertEqual(calls, ["offered"])
            window.close()

    def test_calming_image_display_is_skipped_outside_the_twenty_percent_roll(self) -> None:
        with TemporaryDirectory() as directory:
            image_directory = Path(directory) / ".images"
            image_directory.mkdir()
            image = QPixmap(2, 2)
            image.fill(Qt.GlobalColor.blue)
            self.assertTrue(image.save(str(image_directory / "calm.png")))

            window = SpoonfeedWindow(Path(directory) / "tasks.db")
            with (
                patch("spoonfeed.native.CALMING_IMAGE_DIRECTORY", image_directory),
                patch("spoonfeed.native.random.random", return_value=0.2),
            ):
                window.show_random_calming_image()

            self.assertIsNone(window.calming_image_window)
            window.close()


if __name__ == "__main__":
    unittest.main()

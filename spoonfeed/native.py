"""Native Qt desktop interface for Spoonfeed's core task workflow.

This module owns presentation and user input only. All persistence and task
state rules remain in ``spoonfeed.store.TaskStore`` so later features can be
implemented without coupling them to Qt widgets.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import math
from pathlib import Path
import random
import sqlite3
import sys
from typing import Callable, Optional, Union

from PySide6.QtCore import QDateTime, QEvent, QMimeData, QObject, QPoint, QSettings, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QCloseEvent,
    QDrag,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPixmap,
)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .store import (
    KEEP,
    TAG_DELETED,
    UNTAGGED_NAME,
    Keep,
    Tag,
    TagChange,
    Task,
    TaskStore,
    check_database_file,
    utc_now,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CHECK_OFF_SOUND_PATH = PROJECT_ROOT / "hero.m4a"
CALMING_IMAGE_DIRECTORY = PROJECT_ROOT / ".images"
SUPPORTED_IMAGE_SUFFIXES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
# Used until the user picks a database. It is relative to the directory the
# app is started from, as it has always been.
DEFAULT_DATABASE_PATH = Path("spoonfeed.db")
# The settings key under which the picked database is remembered.
DATABASE_SETTING = "database/path"
DATABASE_FILE_FILTER = "Spoonfeed databases (*.db);;All files (*)"
# The widest a tag name is drawn on a task row before it is cut short, so a
# long name cannot crowd out the task's own name.
TAG_LABEL_MAXIMUM_WIDTH = 120
# Keys the main window already acts on, which a tag hotkey therefore cannot
# use, each with what it does (shown when the user tries to take one).
# Marks a drag as a task row being moved within the task list, so that text
# or files dragged in from elsewhere are not taken for one.
TASK_DRAG_MIME_TYPE = "application/x-spoonfeed-task-row"
# While a row is dragged this close to the top or bottom edge of the list,
# the list scrolls, by this much for each movement of the mouse.
DRAG_SCROLL_MARGIN = 32
DRAG_SCROLL_STEP = 24
RESERVED_HOTKEYS = {
    "N": "opens a new task",
    "M": "opens a new low-energy task",
    "L": "shows low-energy tasks",
    "H": "shows the other tasks",
    "T": "opens the checked-off history",
    "D": "offers a calming image after a check-off",
}


def local_midnight(day: date) -> datetime:
    """Return, in UTC, the moment a calendar day starts where the user is.

    The time zone's rules for that day are used, not the offset in force
    right now: the two differ by an hour across a daylight-saving change.
    (A naive datetime given to ``astimezone`` is read as local time.)
    """
    return datetime.combine(day, datetime.min.time()).astimezone(timezone.utc)


def previous_local_midnight() -> datetime:
    """Return the local midnight that began the previous calendar day in UTC."""
    return local_midnight(datetime.now().astimezone().date() - timedelta(days=1))


class ElidedLabel(QLabel):
    """A one-line label that shortens its text with "…" when space runs out.

    An ordinary ``QLabel`` refuses to be narrower than its text, which makes
    one long task name push its whole row, and so the list, wider than the
    window. This label reports a small minimum width instead and draws as much
    of the text as fits. ``text()`` still returns the full text.
    """

    # How much text stays readable before the "…" at the narrowest size.
    MINIMUM_VISIBLE_CHARACTERS = 4

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt naming convention)
        hint = super().minimumSizeHint()
        metrics = self.fontMetrics()
        margins = self.contentsMargins()
        narrowest = (
            metrics.horizontalAdvance("…")
            + metrics.averageCharWidth() * self.MINIMUM_VISIBLE_CHARACTERS
            + margins.left()
            + margins.right()
        )
        return QSize(min(hint.width(), narrowest), hint.height())

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 (Qt naming convention)
        rectangle = self.contentsRect()
        shown = self.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, rectangle.width())
        # Drawing through the style keeps the palette, style sheet color and
        # disabled look that QLabel's own painting would have used.
        self.style().drawItemText(
            QPainter(self),
            rectangle,
            self.alignment().value,
            self.palette(),
            self.isEnabled(),
            shown,
            self.foregroundRole(),
        )


def two_label_button(label: str, shift_label: str, shift_held: bool) -> QPushButton:
    """Build a row button whose wording depends on whether Shift is held.

    The button is given the width its longer label needs, so pressing or
    releasing Shift changes the wording without resizing or moving anything.
    """
    button = QPushButton(shift_label)
    width = button.sizeHint().width()
    button.setText(label)
    width = max(width, button.sizeHint().width())
    button.setText(shift_label if shift_held else label)
    button.setFixedWidth(width)
    return button


def use_viewport_width(scroll: QScrollArea, container: QWidget) -> None:
    """Keep a scrolling list exactly as wide as its viewport.

    With the default policy the list grows to fit its widest row and gains a
    horizontal scroll range. Ignoring the rows' preferred width makes the
    scroll area hand the list the viewport's width, and the rows shorten their
    text to fit (see :class:`ElidedLabel`). Vertical scrolling is unaffected.
    """
    container.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)


# Returned by a hotkey lookup that finds nothing, since None means untagged.
_NO_TAG_HOTKEY = object()


class TaskDialog(QDialog):
    """The shared native create/edit dialog for every editable task property."""

    def __init__(
        self,
        parent: QWidget,
        task: Optional[Task] = None,
        parent_choices: Optional[list[Task]] = None,
        predecessor_choices: Optional[list[Task]] = None,
        selected_parent_id: Optional[int] = None,
        selected_predecessor_id: Optional[int] = None,
        low_energy: bool = False,
        tags: Optional[list[Tag]] = None,
        selected_tag_id: Optional[int] = None,
    ) -> None:
        """Build the form.

        ``tags`` are the tags to offer and ``selected_tag_id`` the one to
        start on (``None`` for untagged). The tag field appears only when
        there are tags to choose from.
        """
        super().__init__(parent)
        self.setWindowTitle("New task" if task is None else "Edit task")
        self.setModal(True)
        self.setMinimumWidth(460)
        self.delete_series_requested = False

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Task name"))
        self.title_input = QLineEdit(task.title if task else "")
        self.title_input.setPlaceholderText("What needs doing?")
        self.title_input.returnPressed.connect(self.accept)
        layout.addWidget(self.title_input)

        layout.addWidget(QLabel("Notes (optional)"))
        self.notes_input = QTextEdit(task.notes if task else "")
        self.notes_input.setMinimumHeight(120)
        layout.addWidget(self.notes_input)

        self.low_energy_input = QCheckBox("Low energy task")
        self.low_energy_input.setChecked(task.low_energy if task is not None else low_energy)
        self.low_energy_input.setToolTip("Show this task with a subtle blue tint")
        layout.addWidget(self.low_energy_input)

        self.defer_label = QLabel("Show after (local time)")
        layout.addWidget(self.defer_label)
        self.defer_input = QDateTimeEdit()
        self.defer_input.setCalendarPopup(True)
        self.defer_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        initial = task.defer_at if task else utc_now()
        # QDateTime presents this instant in the system's local time zone.
        self.defer_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(initial.timestamp())))
        layout.addWidget(self.defer_input)

        self.repeat_checkbox = QCheckBox("Repeat task")
        self.repeat_checkbox.toggled.connect(self._toggle_repeat_fields)
        layout.addWidget(self.repeat_checkbox)
        self.repeat_fields = QWidget()
        repeat_layout = QVBoxLayout(self.repeat_fields)
        repeat_layout.setContentsMargins(0, 0, 0, 0)
        interval_layout = QHBoxLayout()
        interval_layout.addWidget(QLabel("Repeat every"))
        self.repeat_interval = QSpinBox()
        self.repeat_interval.setRange(1, 1_000_000)
        self.repeat_interval.setValue(1)
        interval_layout.addWidget(self.repeat_interval)
        self.repeat_unit = QComboBox()
        self.repeat_unit.addItem("seconds", 1)
        self.repeat_unit.addItem("minutes", 60)
        self.repeat_unit.addItem("hours", 3_600)
        self.repeat_unit.addItem("days", 86_400)
        self.repeat_unit.setCurrentIndex(2)
        interval_layout.addWidget(self.repeat_unit)
        interval_layout.addStretch()
        repeat_layout.addLayout(interval_layout)
        repeat_layout.addWidget(QLabel("Repeat start (local time)"))
        self.repeat_start_input = QDateTimeEdit()
        self.repeat_start_input.setCalendarPopup(True)
        self.repeat_start_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.repeat_start_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(initial.timestamp())))
        repeat_layout.addWidget(self.repeat_start_input)
        layout.addWidget(self.repeat_fields)

        layout.addWidget(QLabel("Parent task (optional)"))
        self.parent_input = QComboBox()
        self.parent_input.addItem("No parent", None)
        for candidate in parent_choices or []:
            self.parent_input.addItem(candidate.title, candidate.id)
        wanted_parent = task.parent_id if task is not None else selected_parent_id
        if wanted_parent is not None:
            for index in range(self.parent_input.count()):
                if self.parent_input.itemData(index) == wanted_parent:
                    self.parent_input.setCurrentIndex(index)
                    break
        self.parent_input.currentIndexChanged.connect(self._parent_changed)
        layout.addWidget(self.parent_input)

        layout.addWidget(QLabel("Predecessor task (optional)"))
        self.predecessor_input = QComboBox()
        self.predecessor_input.addItem("No predecessor", None)
        for candidate in predecessor_choices or []:
            self.predecessor_input.addItem(candidate.title, candidate.id)
        wanted_predecessor = task.predecessor_id if task is not None else selected_predecessor_id
        if wanted_predecessor is not None:
            for index in range(self.predecessor_input.count()):
                if self.predecessor_input.itemData(index) == wanted_predecessor:
                    self.predecessor_input.setCurrentIndex(index)
                    break
        layout.addWidget(self.predecessor_input)

        self.tag_label = QLabel()
        layout.addWidget(self.tag_label)
        self.tag_input = QComboBox()
        self.tag_input.addItem(UNTAGGED_NAME, None)
        for tag in tags or []:
            self.tag_input.addItem(tag.name, tag.id)
        for index in range(self.tag_input.count()):
            if self.tag_input.itemData(index) == selected_tag_id:
                self.tag_input.setCurrentIndex(index)
                break
        layout.addWidget(self.tag_input)
        # Without any tags the only choice would be "Untagged".
        self.has_tag_choice = bool(tags)
        self.tag_label.setVisible(self.has_tag_choice)
        self.tag_input.setVisible(self.has_tag_choice)

        self.due_checkbox = QCheckBox("Set due date")
        self.due_checkbox.toggled.connect(lambda enabled: self.due_input.setVisible(enabled))
        layout.addWidget(self.due_checkbox)
        self.due_input = QDateTimeEdit()
        self.due_input.setCalendarPopup(True)
        self.due_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        due_initial = task.due_at if task is not None and task.due_at is not None else utc_now() + timedelta(days=1)
        self.due_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(due_initial.timestamp())))
        self.due_checkbox.setChecked(task is not None and task.due_at is not None)
        self.due_input.setVisible(self.due_checkbox.isChecked())
        layout.addWidget(self.due_input)

        if task is not None and task.is_repeating:
            self.repeat_checkbox.setChecked(True)
            self._set_repeat_interval(task.repeat_interval_seconds or 1)
            start = task.repeat_start_at or task.defer_at
            self.repeat_start_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(start.timestamp())))
        self._toggle_repeat_fields(self.repeat_checkbox.isChecked())

        if task is not None and task.is_repeating:
            delete_series = QPushButton("Delete entire series")
            delete_series.setObjectName("delete-series")
            delete_series.setToolTip("Delete every occurrence of this repeating task")
            delete_series.clicked.connect(self._request_series_deletion)
            layout.addWidget(delete_series)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Save)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.title_input.setFocus()

    def accept(self) -> None:
        """Keep the native dialog open until it has a task name."""
        if not self.title_input.text().strip():
            QMessageBox.warning(self, "Could not save task", "A task needs a name")
            return
        super().accept()

    def _request_series_deletion(self) -> None:
        """Close the dialog with an explicit request to delete the full series."""
        self.delete_series_requested = True
        super().accept()

    def _set_repeat_interval(self, seconds: int) -> None:
        """Present an existing interval using the largest exact UI unit."""
        for index, unit_seconds in reversed(list(enumerate((1, 60, 3_600, 86_400)))):
            if seconds % unit_seconds == 0:
                self.repeat_unit.setCurrentIndex(index)
                self.repeat_interval.setValue(seconds // unit_seconds)
                return

    def _toggle_repeat_fields(self, repeating: bool) -> None:
        """A repeating task has a start time instead of a one-off defer time."""
        self.defer_label.setVisible(not repeating)
        self.defer_input.setVisible(not repeating)
        self.repeat_fields.setVisible(repeating)
        self.parent_input.setEnabled(not repeating)
        if repeating and self.parent_input.currentData() is not None:
            self.parent_input.setCurrentIndex(0)
        # A series has a default tag; each occurrence can then be given its
        # own from its row in the task list.
        self.tag_label.setText("Default tag for each occurrence" if repeating else "Tag")

    def _parent_changed(self, _index: int) -> None:
        """Selecting a parent turns a task into a non-repeating child."""
        if self.parent_input.currentData() is not None and self.repeat_checkbox.isChecked():
            self.repeat_checkbox.setChecked(False)

    @staticmethod
    def _utc_value(editor: QDateTimeEdit) -> datetime:
        """Read a native local-time editor and normalize it for TaskStore.

        Qt is asked for the moment in time the editor shows, which it works
        out with the time zone's rules for the date picked. Reading the wall
        clock time and attaching today's UTC offset instead (as this did
        before) is an hour off for any date on the other side of a
        daylight-saving change.
        """
        milliseconds = editor.dateTime().toMSecsSinceEpoch()
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=milliseconds)

    def selected_tag_id(self) -> Union[Optional[int], Keep]:
        """Return the chosen tag, or ``KEEP`` when the form offered no choice."""
        return self.tag_input.currentData() if self.has_tag_choice else KEEP

    def values(self) -> tuple[
        str, str, datetime, Optional[int], Optional[datetime], Optional[int], Optional[int], Optional[datetime], bool
    ]:
        """Return one-off or repeating schedule values in TaskStore's UTC format."""
        if self.repeat_checkbox.isChecked():
            start = self._utc_value(self.repeat_start_input)
            interval_seconds = self.repeat_interval.value() * self.repeat_unit.currentData()
            return self.title_input.text(), self.notes_input.toPlainText(), start, interval_seconds, start, None, self.predecessor_input.currentData(), self._utc_value(self.due_input) if self.due_checkbox.isChecked() else None, self.low_energy_input.isChecked()
        return (
            self.title_input.text(),
            self.notes_input.toPlainText(),
            self._utc_value(self.defer_input),
            None,
            None,
            self.parent_input.currentData(),
            self.predecessor_input.currentData(),
            self._utc_value(self.due_input) if self.due_checkbox.isChecked() else None,
            self.low_energy_input.isChecked(),
        )


class TagsDialog(QDialog):
    """Create and delete tags, and choose which tags the task list shows.

    Creating and deleting take effect at once, through the store. The filter
    is only read by the window when the dialog closes; see
    :meth:`shown_tag_ids`.
    """

    def __init__(self, parent: QWidget, store: TaskStore, shown_tag_ids: Optional[set[Optional[int]]] = None) -> None:
        super().__init__(parent)
        self.store = store
        self.setWindowTitle("Tags")
        self.setModal(True)
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        explanation = QLabel(
            "Checked tags are shown in the task list. Hiding a task hides its subtasks too. "
            "A task that is due is shown whatever its tag. "
            "Give a tag a hotkey to switch the task list to that tag alone with one key press. "
            "Drag tags to put them in the order you want."
        )
        explanation.setWordWrap(True)
        layout.addWidget(explanation)

        self.tag_list = QListWidget()
        self.tag_list.setObjectName("tag-list")
        # "Untagged" is the tag of every task without another one, so it can
        # be filtered like the rest but is not a row that can be deleted.
        hotkeys = {tag_id: hotkey for hotkey, tag_id in store.tag_hotkeys().items()}
        self._add_item(UNTAGGED_NAME, None, shown_tag_ids is None or None in shown_tag_ids, hotkeys.get(None))
        for tag in store.list_tags():
            self._add_item(tag.name, tag.id, shown_tag_ids is None or tag.id in shown_tag_ids, tag.hotkey)
        self.tag_list.currentItemChanged.connect(lambda _current, _previous: self._selection_changed())
        # Tags are dragged into the order they are listed in everywhere.
        self.tag_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.tag_list.setDefaultDropAction(Qt.DropAction.MoveAction)
        # Saved once the list has finished the move: the list is still in
        # the middle of it when it sends this signal.
        self.tag_list.model().rowsMoved.connect(lambda *_: QTimer.singleShot(0, self.save_tag_order))
        layout.addWidget(self.tag_list, 1)

        list_actions = QHBoxLayout()
        show_all = QPushButton("Show all")
        show_all.clicked.connect(self.show_all)
        list_actions.addWidget(show_all)
        self.delete_button = QPushButton("Delete tag")
        self.delete_button.setObjectName("delete-tag")
        self.delete_button.clicked.connect(self.delete_selected_tag)
        list_actions.addWidget(self.delete_button)
        list_actions.addStretch()
        # The hotkey of the highlighted tag. Typing a letter or digit assigns
        # it at once; emptying the field removes it.
        list_actions.addWidget(QLabel("Hotkey"))
        self.hotkey_input = QLineEdit()
        self.hotkey_input.setObjectName("tag-hotkey")
        self.hotkey_input.setFixedWidth(44)
        self.hotkey_input.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hotkey_input.setToolTip(
            "In the task list, pressing this key shows only the highlighted tag. Press it again to show all tags."
        )
        self.hotkey_input.textEdited.connect(self.set_selected_hotkey)
        list_actions.addWidget(self.hotkey_input)
        layout.addLayout(list_actions)

        new_tag = QHBoxLayout()
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("New tag name")
        self.name_input.returnPressed.connect(self.add_tag)
        new_tag.addWidget(self.name_input, 1)
        add = QPushButton("Add tag")
        add.clicked.connect(self.add_tag)
        new_tag.addWidget(add)
        layout.addLayout(new_tag)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)
        # Return in the name field must add the tag, not press whichever
        # button the dialog would otherwise treat as its default.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self._selection_changed()

    # Item data: the tag's id (None for untagged), its name, and its hotkey.
    # The name is kept apart from the shown text, which may include the hotkey.
    TAG_ID_ROLE = Qt.ItemDataRole.UserRole
    NAME_ROLE = Qt.ItemDataRole.UserRole + 1
    HOTKEY_ROLE = Qt.ItemDataRole.UserRole + 2

    def _add_item(
        self, name: str, tag_id: Optional[int], shown: bool, hotkey: Optional[str] = None
    ) -> QListWidgetItem:
        item = QListWidgetItem(self.tag_list)
        item.setData(self.TAG_ID_ROLE, tag_id)
        item.setData(self.NAME_ROLE, name)
        self._show_item_hotkey(item, hotkey)
        # Not a drop target itself: a dragged tag lands between two tags,
        # never on top of one.
        item.setFlags((item.flags() | Qt.ItemFlag.ItemIsUserCheckable) & ~Qt.ItemFlag.ItemIsDropEnabled)
        if tag_id is None:
            # "Untagged" is not a tag the user made, and stays first.
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsDragEnabled)
        item.setCheckState(Qt.CheckState.Checked if shown else Qt.CheckState.Unchecked)
        return item

    def _show_item_hotkey(self, item: QListWidgetItem, hotkey: Optional[str]) -> None:
        """Remember a tag's hotkey on its list item and show it after the name."""
        item.setData(self.HOTKEY_ROLE, hotkey)
        name = item.data(self.NAME_ROLE)
        item.setText(f"{name}   [{hotkey}]" if hotkey else name)

    def save_tag_order(self) -> None:
        """Store the order the tags were dragged into."""
        items = [self.tag_list.item(index) for index in range(self.tag_list.count())]
        untagged = next((item for item in items if item.data(self.TAG_ID_ROLE) is None), None)
        if untagged is not None and self.tag_list.row(untagged) != 0:
            # A tag was dropped above "Untagged"; put that back on top.
            was_current = self.tag_list.currentItem()
            self.tag_list.insertItem(0, self.tag_list.takeItem(self.tag_list.row(untagged)))
            self.tag_list.setCurrentItem(was_current)
        tag_ids = [item.data(self.TAG_ID_ROLE) for item in items if item.data(self.TAG_ID_ROLE) is not None]
        try:
            self.store.reorder_tags(tag_ids)
        except ValueError as error:
            QMessageBox.warning(self, "Could not reorder tags", str(error))

    def _selection_changed(self) -> None:
        """Point the delete button and the hotkey field at the highlighted tag."""
        current = self.tag_list.currentItem()
        # Only a tag the user made can be deleted; any tag can have a hotkey.
        self.delete_button.setEnabled(current is not None and current.data(self.TAG_ID_ROLE) is not None)
        self.hotkey_input.setEnabled(current is not None)
        self.hotkey_input.setText((current.data(self.HOTKEY_ROLE) or "") if current is not None else "")

    def set_selected_hotkey(self, text: str) -> None:
        """Give the highlighted tag the typed hotkey, or remove it if empty."""
        current = self.tag_list.currentItem()
        if current is None:
            return
        previous = current.data(self.HOTKEY_ROLE) or ""
        typed = text.strip().upper()
        if len(typed) > 1 and previous:
            # Typed next to the key already there: the new character is
            # meant to replace it, wherever the cursor happened to be.
            typed = typed.replace(previous, "", 1)
        hotkey = typed[-1:]
        try:
            if hotkey in RESERVED_HOTKEYS:
                raise ValueError(f"{hotkey} already {RESERVED_HOTKEYS[hotkey]}")
            stored = self.store.set_tag_hotkey(current.data(self.TAG_ID_ROLE), hotkey)
        except ValueError as error:
            QMessageBox.warning(self, "Could not set hotkey", str(error))
            # Put back what is actually assigned.
            self.hotkey_input.setText(current.data(self.HOTKEY_ROLE) or "")
            return
        self._show_item_hotkey(current, stored)
        self.hotkey_input.setText(stored or "")

    def add_tag(self) -> None:
        """Create the tag named in the text field; it starts out shown."""
        try:
            tag = self.store.create_tag(self.name_input.text())
        except ValueError as error:
            QMessageBox.warning(self, "Could not add tag", str(error))
            return
        self.tag_list.setCurrentItem(self._add_item(tag.name, tag.id, True))
        self.name_input.clear()

    def delete_selected_tag(self) -> None:
        """Delete the highlighted tag after the user confirms."""
        current = self.tag_list.currentItem()
        if current is None or current.data(Qt.ItemDataRole.UserRole) is None:
            return
        answer = QMessageBox.question(
            self,
            "Delete tag",
            f'Delete the tag "{current.data(self.NAME_ROLE)}"?\n\nTasks that have it become untagged.',
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self.store.delete_tag(current.data(Qt.ItemDataRole.UserRole))
        except ValueError as error:
            QMessageBox.warning(self, "Could not delete tag", str(error))
            return
        self.tag_list.takeItem(self.tag_list.row(current))
        self._selection_changed()

    def show_all(self) -> None:
        """Check every tag, which turns the filter off."""
        for index in range(self.tag_list.count()):
            self.tag_list.item(index).setCheckState(Qt.CheckState.Checked)

    def shown_tag_ids(self) -> Optional[set[Optional[int]]]:
        """Return the checked tags (``None`` in the set is "untagged").

        The result is ``None`` when every tag is checked: no filter at all,
        so tags created later are shown too.
        """
        items = [self.tag_list.item(index) for index in range(self.tag_list.count())]
        checked = {
            item.data(Qt.ItemDataRole.UserRole) for item in items if item.checkState() == Qt.CheckState.Checked
        }
        return None if len(checked) == len(items) else checked


def describe_tag_change(change: TagChange) -> str:
    """Put one tag-history entry into a line: when, from what, to what, and why."""
    when = change.changed_at.astimezone().strftime("%Y-%m-%d %H:%M")
    line = f"{when} · {change.from_tag_name or UNTAGGED_NAME} → {change.to_tag_name or UNTAGGED_NAME}"
    if change.cause == TAG_DELETED:
        line += " (the tag was deleted)"
    return line


class TagHistoryDialog(QDialog):
    """A read-only list of every change of one task's tag, oldest first."""

    def __init__(self, parent: QWidget, task: Task, current_tag_name: str, changes: list[TagChange]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Tag history")
        self.setModal(True)
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        heading = ElidedLabel(task.title)
        heading.setToolTip(task.title)
        heading_font = heading.font()
        heading_font.setBold(True)
        heading.setFont(heading_font)
        layout.addWidget(heading)
        layout.addWidget(QLabel(f"Current tag: {current_tag_name}"))
        self.change_list = QListWidget()
        self.change_list.setObjectName("tag-change-list")
        for change in changes:
            line = describe_tag_change(change)
            if task.occurrence_at is not None and change.occurrence_at is None:
                # In an occurrence's history, a change it only inherited.
                line += " (series default)"
            self.change_list.addItem(line)
        if not changes:
            self.change_list.addItem("This task's tag has not changed since it was created.")
        layout.addWidget(self.change_list, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.accept)
        layout.addWidget(buttons)


def quiet_text_style(palette: QPalette) -> str:
    """Return the style sheet for text that should stay in the background.

    In a light theme that is the palette's own mid grey. In a dark theme the
    same role is a dark grey that all but disappears into the background, so
    the colour is instead taken most of the way from the background to the
    normal text colour.
    """
    background = palette.color(QPalette.ColorRole.Window)
    if background.lightness() >= 128:
        return "color: palette(mid);"
    text = palette.color(QPalette.ColorRole.WindowText)
    share = 0.65  # Of the text colour; the rest is background.
    blend = QColor(
        round(text.red() * share + background.red() * (1 - share)),
        round(text.green() * share + background.green() * (1 - share)),
        round(text.blue() * share + background.blue() * (1 - share)),
    )
    return f"color: {blend.name()};"


class TaskListContainer(QWidget):
    """The widget holding the task rows, which a dragged row can be dropped on.

    It only passes on what happens; ``SpoonfeedWindow`` decides where a row
    may go. Each callback gets the vertical position of the mouse in this
    widget. ``on_drag_move`` answers whether a drop there would be accepted.
    """

    def __init__(
        self,
        on_drag_move: Callable[[int], bool],
        on_drop: Callable[[int], None],
        on_drag_leave: Callable[[], None],
    ) -> None:
        super().__init__()
        self.on_drag_move = on_drag_move
        self.on_drop = on_drop
        self.on_drag_leave = on_drag_leave
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasFormat(TASK_DRAG_MIME_TYPE):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if event.mimeData().hasFormat(TASK_DRAG_MIME_TYPE) and self.on_drag_move(event.position().toPoint().y()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self.on_drag_leave()
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasFormat(TASK_DRAG_MIME_TYPE):
            self.on_drop(event.position().toPoint().y())
            event.acceptProposedAction()
        else:
            event.ignore()


class TaskRow(QFrame):
    """A visible task with native per-task actions and double-click editing."""

    def __init__(
        self,
        task: Task,
        shift_held: bool,
        on_edit: Callable[[Task], None],
        on_close: Callable[[Task], None],
        on_dismiss: Callable[[Task], None],
        on_add_subtask: Callable[[Task], None],
        on_add_successor: Callable[[Task], None],
        on_toggle_star: Callable[[Task], None],
        predecessor_title: Optional[str] = None,
        successor_titles: Optional[list[str]] = None,
        occurrence_predecessor_at: Optional[datetime] = None,
        tags: Optional[list[Tag]] = None,
        on_set_tag: Optional[Callable[[Task, Optional[int]], None]] = None,
        on_show_tag_history: Optional[Callable[[Task], None]] = None,
        on_start_drag: Optional[Callable[["TaskRow", QPoint], None]] = None,
    ) -> None:
        super().__init__()
        self.task = task
        self.on_edit = on_edit
        # Called when the user starts dragging this row to reorder it. Only
        # open tasks have a place in the order to change.
        self.on_start_drag = on_start_drag if task.is_active else None
        # Where the left button went down, until it is released or a drag starts.
        self._press_position: Optional[QPoint] = None
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFrameShadow(QFrame.Shadow.Raised)
        if task.low_energy:
            # A tint communicates that this is suitable for a low-capacity
            # moment without forcing a light color into a dark system theme.
            self.setObjectName("low-energy-task")
            palette = self.palette()
            base = palette.color(QPalette.ColorRole.Window)
            blue = QColor("#4c9dce")
            # Blend a small amount of blue into the current theme background.
            # That preserves the contrast Qt already chose for task text.
            tint_strength = 0.12
            palette.setColor(
                QPalette.ColorRole.Window,
                QColor(
                    round(base.red() * (1 - tint_strength) + blue.red() * tint_strength),
                    round(base.green() * (1 - tint_strength) + blue.green() * tint_strength),
                    round(base.blue() * (1 - tint_strength) + blue.blue() * tint_strength),
                ),
            )
            self.setPalette(palette)
            self.setAutoFillBackground(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10 + task.depth * 24, 8, 10, 8)

        if task.is_active:
            star = QToolButton()
            star.setObjectName("task-star")
            star.setText("★" if task.starred else "☆")
            star.setToolTip("Remove daily star" if task.starred else "Add daily star")
            star.setAutoRaise(True)
            star.setStyleSheet(
                "QToolButton { border: none; font-size: 21px; padding: 0 4px; "
                f"color: {'#e0ad00' if task.starred else '#6f7782'}; }}"
            )
            star.clicked.connect(lambda: on_toggle_star(task))
            layout.addWidget(star)
        # The name and the dependency cues contain task names of any length,
        # so they are the parts of a row that give way when it is too narrow.
        title = ElidedLabel(task.title)
        title.setObjectName("task-title")
        title.setToolTip(task.title)
        title_font = title.font()
        title_font.setBold(True)
        title.setFont(title_font)
        title.installEventFilter(self)
        layout.addWidget(title, 1)
        if predecessor_title is not None:
            dependency = ElidedLabel(f"after: {predecessor_title}")
            dependency.setObjectName("dependency-indicator")
            dependency.setStyleSheet("color: #477795; font-weight: 600;")
            dependency.setToolTip(f"Successor task: complete {predecessor_title} first")
            dependency.installEventFilter(self)
            layout.addWidget(dependency)
        if occurrence_predecessor_at is not None:
            previous = occurrence_predecessor_at.astimezone().strftime("%Y-%m-%d %H:%M")
            dependency = ElidedLabel(f"after: previous occurrence · {previous}")
            dependency.setObjectName("dependency-indicator")
            dependency.setStyleSheet("color: #477795; font-weight: 600;")
            dependency.setToolTip("Successor occurrence: complete the previous occurrence first")
            dependency.installEventFilter(self)
            layout.addWidget(dependency)
        if successor_titles:
            successors = ", ".join(successor_titles)
            dependency = ElidedLabel(f"unlocks: {successors}")
            dependency.setObjectName("dependency-indicator")
            dependency.setStyleSheet("color: #477795; font-weight: 600;")
            dependency.setToolTip(f"Predecessor task for: {successors}")
            dependency.installEventFilter(self)
            layout.addWidget(dependency)
        if task.is_repeating and task.occurrence_at is not None:
            occurrence = task.occurrence_at.astimezone().strftime("%Y-%m-%d %H:%M")
            # Just the word: the time this occurrence was scheduled for is
            # in the tooltip, for telling two occurrences apart.
            schedule = QLabel("repeats")
            schedule.setObjectName("task-repeats")
            schedule.setStyleSheet(quiet_text_style(self.palette()))
            schedule.setToolTip(f"This is one occurrence of a repeating task, scheduled for {occurrence}")
            schedule.installEventFilter(self)
            layout.addWidget(schedule)
        if task.notes:
            notes = QLabel("notes")
            notes.setToolTip(task.notes)
            # Notes are useful task metadata, so make their indicator easier to spot.
            notes.setStyleSheet("color: #5f7184;")
            notes.installEventFilter(self)
            layout.addWidget(notes)

        if not task.is_active:
            if task.completed_at is not None:
                status_text = "completed"
            else:
                # A task closed with Won't do is stored like a deleted one,
                # with a flag that keeps the two apart.
                status_text = "won't do" if task.wont_do else "deleted"
            status = QLabel(status_text)
            status.setObjectName("task-status")
            status.setStyleSheet("color: #9aa0a6;")
            layout.addWidget(status)
            return

        if tags and on_set_tag is not None:
            # The row shows the task's tag and changes it from a menu. On a
            # repeating task this is the tag of the one occurrence shown.
            tag_names = {tag.id: tag.name for tag in tags}
            tag_name = tag_names.get(task.tag_id, UNTAGGED_NAME)
            tag_button = QToolButton()
            tag_button.setObjectName("task-tag")
            tag_button.setAutoRaise(True)
            tag_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            tag_button.setText(
                tag_button.fontMetrics().elidedText(tag_name, Qt.TextElideMode.ElideRight, TAG_LABEL_MAXIMUM_WIDTH)
            )
            tag_button.setToolTip(f"Tag: {tag_name}. Click to change it.")
            tag_menu = QMenu(tag_button)
            for tag_id, name in [(None, UNTAGGED_NAME), *tag_names.items()]:
                action = tag_menu.addAction(name)
                action.setCheckable(True)
                action.setChecked(tag_id == task.tag_id)
                action.triggered.connect(lambda _checked=False, chosen=tag_id: on_set_tag(task, chosen))
            if on_show_tag_history is not None:
                tag_menu.addSeparator()
                tag_menu.addAction("Tag history…", lambda: on_show_tag_history(task))
            tag_button.setMenu(tag_menu)
            layout.addWidget(tag_button)

        # Every button is as wide as the longer of its two labels, so holding
        # Shift rewords the buttons without resizing or shifting them.
        close = two_label_button("Complete", "Delete occurrence" if task.is_repeating else "Delete", shift_held)
        close.setObjectName("task-close")
        close.clicked.connect(lambda: on_close(task))
        layout.addWidget(close)
        dismiss = two_label_button("Already done", "Won't do", shift_held)
        dismiss.setObjectName("task-dismiss")
        dismiss.setToolTip(
            "Close this task as something you decided not to do"
            if shift_held
            else "Check this task off quietly, without the sound or the image offer"
        )
        dismiss.clicked.connect(lambda: on_dismiss(task))
        layout.addWidget(dismiss)
        if not task.is_repeating:
            add_related = two_label_button("Add subtask", "Add successor", shift_held)
            add_related.setObjectName("task-add-related")
            add_related.clicked.connect(
                lambda: on_add_successor(task) if shift_held else on_add_subtask(task)
            )
            layout.addWidget(add_related)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.MouseButtonDblClick:
            self.on_edit(self.task)
            return True
        return super().eventFilter(watched, event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self.on_edit(self.task)
        event.accept()

    # Dragging a row reorders it. The row's labels pass mouse events they do
    # not use up to the row, so a drag can start anywhere on it except on a
    # button. A press only becomes a drag once the mouse has moved a little,
    # which keeps clicks and double-clicks working.

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.on_start_drag is not None:
            self._press_position = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._press_position is not None
            and self.on_start_drag is not None
            and event.buttons() & Qt.MouseButton.LeftButton
            and (event.position().toPoint() - self._press_position).manhattanLength()
            >= QApplication.startDragDistance()
        ):
            pressed_at = self._press_position
            self._press_position = None
            # Nothing may touch this row after the call: the list is rebuilt
            # when the drag ends.
            self.on_start_drag(self, pressed_at)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._press_position = None
        super().mouseReleaseEvent(event)


class CompletedHistoryRow(QFrame):
    """A read-only entry in the checked-off-task history window."""

    def __init__(self, task: Task) -> None:
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        title = ElidedLabel(task.title)
        title.setObjectName("task-title")
        title.setToolTip(task.title)
        title_font = title.font()
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title, 1)
        if task.is_repeating and task.occurrence_at is not None:
            occurrence = QLabel(f"occurrence · {task.occurrence_at.astimezone().strftime('%Y-%m-%d %H:%M')}")
            occurrence.setStyleSheet(quiet_text_style(self.palette()))
            layout.addWidget(occurrence)
        if task.notes:
            notes = QLabel("notes")
            notes.setToolTip(task.notes)
            notes.setStyleSheet("color: #5f7184;")
            layout.addWidget(notes)
        if task.completed_at is not None:
            completed = QLabel(task.completed_at.astimezone().strftime("checked off · %Y-%m-%d %H:%M"))
            completed.setStyleSheet("color: #5f7184;")
            layout.addWidget(completed)


class CompletedHistoryWindow(QWidget):
    """A separate, filterable view of tasks checked off since a local datetime."""

    def __init__(self, store: TaskStore) -> None:
        super().__init__()
        self.store = store
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Checked off tasks")
        self.setMinimumSize(600, 320)

        layout = QVBoxLayout(self)
        filter_layout = QHBoxLayout()
        filter_layout.addWidget(QLabel("Checked off since"))
        self.since_input = QDateTimeEdit()
        self.since_input.setCalendarPopup(True)
        self.since_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.since_input.setDateTime(QDateTime.fromSecsSinceEpoch(int(previous_local_midnight().timestamp())))
        self.since_input.dateTimeChanged.connect(lambda _value: self.refresh())
        filter_layout.addWidget(self.since_input)
        filter_layout.addStretch()
        layout.addLayout(filter_layout)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.task_container = QWidget()
        self.task_layout = QVBoxLayout(self.task_container)
        self.task_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(self.task_container)
        use_viewport_width(scroll, self.task_container)
        self.task_scroll = scroll
        layout.addWidget(scroll, 1)
        self.refresh()

    def refresh(self) -> None:
        """Rebuild history whenever the lower datetime bound changes."""
        while self.task_layout.count():
            item = self.task_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        since = TaskDialog._utc_value(self.since_input)
        tasks = self.store.list_completed_since(since)
        if not tasks:
            empty = QLabel("No tasks checked off since this time.")
            empty.setStyleSheet("color: #9aa0a6;")
            self.task_layout.addWidget(empty)
            return
        for task in tasks:
            self.task_layout.addWidget(CompletedHistoryRow(task))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        """Let Escape dismiss this auxiliary history window."""
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)


class CalmingImageWindow(QWidget):
    """A transient image viewer that closes on any keypress."""

    # QWidget.close() normally hides a top-level window instead of destroying
    # it, so the main window needs an explicit lifecycle notification.
    image_closed = Signal()

    def __init__(self, image_path: Path) -> None:
        super().__init__()
        self.setWindowTitle("A moment for yourself")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        image = QPixmap(str(image_path))
        label = QLabel()
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        screen = QApplication.primaryScreen().availableGeometry()
        label.setPixmap(image.scaled(
            int(screen.width() * 0.8),
            int(screen.height() * 0.8),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))
        layout = QVBoxLayout(self)
        layout.addWidget(label)
        self.resize(label.pixmap().size())
        # An image is a brief reset, not a modal screen that can be forgotten.
        QTimer.singleShot(60_000, self.close)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        self.close()
        event.accept()

    def closeEvent(self, event: QCloseEvent) -> None:
        """Tell Spoonfeed it can offer an image after the viewer is dismissed."""
        self.image_closed.emit()
        super().closeEvent(event)


class SpoonfeedWindow(QMainWindow):
    """Main native window showing active, non-deferred tasks oldest first."""

    def __init__(
        self, database_path: str | Path = DEFAULT_DATABASE_PATH, settings: Optional[QSettings] = None
    ) -> None:
        """Open ``database_path``.

        ``settings`` is where a database picked in the window is remembered
        for the next launch. Without it (as in the tests) a pick lasts only
        as long as the window.
        """
        super().__init__()
        self.database_path = Path(database_path)
        self.settings = settings
        self.store = TaskStore(self.database_path)
        self.shift_held = False
        self.last_check_off_at: Optional[datetime] = None
        self.image_prompt_used = False
        self.calming_image_window: Optional[CalmingImageWindow] = None
        self.completed_history_window: Optional[CompletedHistoryWindow] = None
        self._setup_check_off_sound()
        # The initial view tracks the clock; the picker becomes a fixed as-of
        # view only after the user intentionally changes it.
        self.viewing_now = True
        # None means show all tasks; booleans select one energy category.
        self.energy_filter: Optional[bool] = None
        # None means show every tag; otherwise the set of tags to show, in
        # which None stands for untagged tasks.
        self.tag_filter: Optional[set[Optional[int]]] = None
        # Hotkey character -> the tag it selects (None is untagged). Kept in
        # step with the database by every refresh.
        self.tag_hotkeys: dict[str, Optional[int]] = {}
        self.setMinimumSize(720, 360)
        self._build_layout()
        self._show_database_name()
        QApplication.instance().installEventFilter(self)  # type: ignore[union-attr]
        self.refresh_timer = QTimer(self)
        # Refresh exactly when the next deferred task becomes eligible rather
        # than on a polling cadence that can leave it hidden for nearly a minute.
        self.refresh_timer.setSingleShot(True)
        self.refresh_timer.timeout.connect(self.refresh)
        self.star_reset_timer = QTimer(self)
        self.star_reset_timer.setSingleShot(True)
        self.star_reset_timer.timeout.connect(self._reset_daily_stars)
        self._schedule_daily_star_reset()
        self.refresh()

    def _build_layout(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        header = QHBoxLayout()
        heading = QLabel("Spoonfeed")
        heading_font = heading.font()
        heading_font.setPointSize(18)
        heading_font.setBold(True)
        heading.setFont(heading_font)
        header.addWidget(heading)
        header.addStretch()
        new_task = QPushButton("New task (N)")
        new_task.clicked.connect(lambda: self.open_create())
        header.addWidget(new_task)
        history = QPushButton("Checked off since (T)")
        history.clicked.connect(self.open_completed_history)
        header.addWidget(history)
        # Opening and creating are separate entries because a single "save"
        # panel would ask whether to replace an existing database, which is
        # never what opening one means.
        self.database_button = QPushButton("Database")
        self.database_button.setObjectName("database-button")
        database_menu = QMenu(self.database_button)
        database_menu.addAction("Open database…", self.choose_existing_database)
        database_menu.addAction("New database…", self.choose_new_database)
        self.database_button.setMenu(database_menu)
        header.addWidget(self.database_button)
        layout.addLayout(header)
        hint = QLabel(
            "Double-click a task to edit. Drag a task to reorder it. "
            "Hold Shift for Delete, Won't do, and Add successor actions."
        )
        # Wrapping keeps this line from setting how narrow the window can be.
        hint.setWordWrap(True)
        layout.addWidget(hint)

        view_bar = QHBoxLayout()
        view_bar.addWidget(QLabel("View as of"))
        self.as_of_input = QDateTimeEdit()
        self.as_of_input.setCalendarPopup(True)
        self.as_of_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.as_of_input.setDateTime(QDateTime.currentDateTime())
        self.as_of_input.dateTimeChanged.connect(self._set_custom_as_of_view)
        view_bar.addWidget(self.as_of_input)
        now_button = QPushButton("Now")
        now_button.clicked.connect(self.use_current_time_view)
        view_bar.addWidget(now_button)
        view_bar.addWidget(QLabel("Energy"))
        self.energy_filter_group = QButtonGroup(self)
        self.energy_filter_group.setExclusive(True)
        self.energy_filter_buttons: dict[Optional[bool], QToolButton] = {}
        for label, value, object_name in (
            ("All", None, "energy-filter-all"),
            ("Low energy", True, "energy-filter-low"),
            ("Other tasks", False, "energy-filter-other"),
        ):
            button = QToolButton()
            button.setObjectName(object_name)
            button.setText(label)
            button.setCheckable(True)
            button.setToolTip(f"Show {label.lower()} tasks")
            button.clicked.connect(lambda _checked=False, selected=value: self.set_energy_filter(selected))
            self.energy_filter_group.addButton(button)
            self.energy_filter_buttons[value] = button
            view_bar.addWidget(button)
        self.energy_filter_buttons[None].setChecked(True)
        self.tags_button = QPushButton()
        self.tags_button.setObjectName("tags-button")
        self.tags_button.setToolTip("Create or delete tags, and choose which tags to show")
        self.tags_button.clicked.connect(self.open_tags)
        view_bar.addWidget(self.tags_button)
        self.show_successors_input = QCheckBox("Show successor tasks")
        self.show_successors_input.toggled.connect(lambda _value: self.refresh())
        view_bar.addWidget(self.show_successors_input)
        self.show_recent_input = QCheckBox("Show recently closed since")
        self.show_recent_input.toggled.connect(lambda _value: self.refresh())
        view_bar.addWidget(self.show_recent_input)
        self.recent_since_input = QDateTimeEdit()
        self.recent_since_input.setCalendarPopup(True)
        self.recent_since_input.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.recent_since_input.setDateTime(QDateTime.currentDateTime().addDays(-1))
        self.recent_since_input.dateTimeChanged.connect(lambda _value: self.refresh())
        view_bar.addWidget(self.recent_since_input)
        view_bar.addStretch()
        layout.addLayout(view_bar)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.task_container = TaskListContainer(self._task_drag_moved, self._task_dropped, self._hide_drop_line)
        self.task_layout = QVBoxLayout(self.task_container)
        self.task_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        # The task whose row is being dragged, while a drag is under way.
        self.dragged_task: Optional[Task] = None
        # Set when the list should have been rebuilt during a drag; it is
        # rebuilt when the drag ends instead (see ``refresh``).
        self._refresh_after_drag = False
        # A line across the list showing where the dragged row would land.
        self.drop_line = QFrame(self.task_container)
        self.drop_line.setObjectName("task-drop-line")
        self.drop_line.setFixedHeight(3)
        self.drop_line.setStyleSheet("background-color: palette(highlight);")
        self.drop_line.hide()
        scroll.setWidget(self.task_container)
        use_viewport_width(scroll, self.task_container)
        self.task_scroll = scroll
        layout.addWidget(scroll, 1)

    def _show_database_name(self) -> None:
        """Say which database is open: its name in the title, its path on hover."""
        self.setWindowTitle(f"Spoonfeed — {self.database_path.name}")
        self.database_button.setToolTip(f"Open or create a database. Now open: {self.database_path.resolve()}")

    def choose_existing_database(self) -> None:
        """Let the user pick an existing database file and switch to it."""
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Open database", str(self.database_path.resolve().parent), DATABASE_FILE_FILTER
        )
        if chosen:
            self.open_database(chosen)

    def choose_new_database(self) -> None:
        """Let the user name a new, empty database and switch to it."""
        chosen, _filter = QFileDialog.getSaveFileName(
            self, "New database", str(self.database_path.resolve().parent / "tasks.db"), DATABASE_FILE_FILTER
        )
        if not chosen:
            return
        if Path(chosen).exists():
            # The file panel may already have asked about replacing the file.
            # Spoonfeed never erases a file to make room for a database.
            QMessageBox.warning(
                self,
                "Could not create database",
                f"{chosen} already exists and was left untouched.\n\n"
                "Use Open database to open it, or choose a new name.",
            )
            return
        self.open_database(chosen)

    def open_database(self, database_path: str | Path) -> bool:
        """Switch the window to another database file, creating it if new.

        The current database stays open, and nothing changes, unless the
        other one opens successfully. Returns whether the switch happened.
        Undo history belongs to a store, so it starts empty after a switch.
        """
        path = Path(database_path).resolve()
        try:
            check_database_file(path)
            store = TaskStore(path)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Could not open database", str(error))
            return False
        if self.completed_history_window is not None:
            # It lists the old database's tasks and holds on to its store.
            self.completed_history_window.close()
        self.store.close()
        self.store = store
        self.database_path = path
        # A check-off in the previous database earns no image offer here.
        self.last_check_off_at = None
        self.image_prompt_used = False
        # Tag ids belong to a database, so a filter cannot carry over.
        self.tag_filter = None
        if self.settings is not None:
            self.settings.setValue(DATABASE_SETTING, str(path))
        self._show_database_name()
        self.refresh()
        return True

    def _setup_check_off_sound(self) -> None:
        """Prepare the optional check-off audio once for low-latency playback."""
        self.check_off_sound_path = CHECK_OFF_SOUND_PATH
        self.check_off_player: Optional[QMediaPlayer] = None
        if not self.check_off_sound_path.is_file():
            return
        self.check_off_audio = QAudioOutput(self)
        self.check_off_audio.setVolume(1.0)
        self.check_off_player = QMediaPlayer(self)
        self.check_off_player.setAudioOutput(self.check_off_audio)
        self.check_off_player.setSource(QUrl.fromLocalFile(str(self.check_off_sound_path)))

    def play_check_off_sound(self) -> None:
        """Play ``hero.m4a`` after a successful completion, restarting if needed."""
        if self.check_off_player is None:
            return
        self.check_off_player.setPosition(0)
        self.check_off_player.play()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Provide task shortcuts without stealing text input from a dialog."""
        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            modifiers = event.modifiers()
            has_command = bool(modifiers & (Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.ControlModifier))
            if event.key() == Qt.Key.Key_Z and has_command and QApplication.activeModalWidget() is None:
                changed = self.store.redo() if modifiers & Qt.KeyboardModifier.ShiftModifier else self.store.undo()
                if changed:
                    self.refresh()
                return True
            if event.key() == Qt.Key.Key_D and self._can_handle_global_key() and self._can_offer_completed_image():
                self.offer_completed_image()
                return True
            if event.key() == Qt.Key.Key_T and self._can_open_new_task():
                self.open_completed_history()
                return True
            if event.key() == Qt.Key.Key_H and self._can_open_new_task():
                self.toggle_energy_filter(False)
                return True
            if event.key() == Qt.Key.Key_L and self._can_open_new_task():
                self.toggle_energy_filter(True)
                return True
            if event.key() == Qt.Key.Key_Shift and not self.shift_held:
                self.shift_held = True
                self.refresh()
            elif event.key() == Qt.Key.Key_M and self._can_open_new_task():
                self.open_create(low_energy=True)
                return True
            elif event.key() == Qt.Key.Key_N and self._can_open_new_task():
                self.open_create()
                return True
            elif (
                not has_command
                and not modifiers & Qt.KeyboardModifier.AltModifier
                and self._tag_for_key(event.key()) is not _NO_TAG_HOTKEY
                and self._can_open_new_task()
            ):
                self.toggle_tag_filter(self._tag_for_key(event.key()))  # type: ignore[arg-type]
                return True
        elif event.type() == QEvent.Type.KeyRelease and isinstance(event, QKeyEvent):
            if event.key() == Qt.Key.Key_Shift and self.shift_held:
                self.shift_held = False
                self.refresh()
        return super().eventFilter(watched, event)

    def _can_open_new_task(self) -> bool:
        focus = QApplication.focusWidget()
        return not isinstance(focus, (QLineEdit, QTextEdit, QDateTimeEdit)) and QApplication.activeModalWidget() is None

    def _can_handle_global_key(self) -> bool:
        """Allow D unless a dialog or the image window currently owns input.

        Date editors can retain focus after a row refresh, so this completion
        action must not be restricted to a particular focused child widget.
        """
        return QApplication.activeModalWidget() is None and self.calming_image_window is None

    def _can_offer_completed_image(self) -> bool:
        """The D flow is available once during the minute after a check-off."""
        return (
            self.last_check_off_at is not None
            and not self.image_prompt_used
            and utc_now() - self.last_check_off_at <= timedelta(minutes=1)
        )

    def offer_completed_image(self) -> None:
        """Ask once whether to display a random calming image after completion."""
        if not self._can_offer_completed_image():
            return
        # Pressing D consumes this completion's offer even if the user cancels.
        self.image_prompt_used = True
        prompt = QMessageBox(self)
        prompt.setWindowTitle("Display image?")
        prompt.setText("Display a calming image?")
        confirm = prompt.addButton("Confirm", QMessageBox.ButtonRole.AcceptRole)
        prompt.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        prompt.setDefaultButton(confirm)
        prompt.exec()
        if prompt.clickedButton() is confirm:
            self.show_random_calming_image()

    def show_random_calming_image(self) -> None:
        """With a 20% chance, open a random usable image from ``.images``."""
        # Most confirmations intentionally return to the task list without an
        # image, keeping this as an occasional rather than habitual reward.
        if random.random() >= 0.2:
            return
        if not CALMING_IMAGE_DIRECTORY.is_dir():
            QMessageBox.information(self, "No images found", "Add images to .images to use this feature.")
            return
        candidates = [
            path for path in CALMING_IMAGE_DIRECTORY.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
        ]
        random.shuffle(candidates)
        for image_path in candidates:
            if not QPixmap(str(image_path)).isNull():
                self.calming_image_window = CalmingImageWindow(image_path)
                self.calming_image_window.image_closed.connect(self._clear_calming_image_window)
                self.calming_image_window.show()
                self.calming_image_window.activateWindow()
                self.calming_image_window.setFocus()
                return
        QMessageBox.information(self, "No images found", "No supported image files were found in .images.")

    def _clear_calming_image_window(self) -> None:
        """Clear a hidden viewer so the next completion can offer another image."""
        self.calming_image_window = None

    def open_completed_history(self) -> None:
        """Open the checked-off-only history window, or bring it forward."""
        if self.completed_history_window is None:
            self.completed_history_window = CompletedHistoryWindow(self.store)
            self.completed_history_window.destroyed.connect(self._clear_completed_history_window)
        self.completed_history_window.refresh()
        self.completed_history_window.show()
        self.completed_history_window.raise_()
        self.completed_history_window.activateWindow()

    def _clear_completed_history_window(self) -> None:
        """Drop the deleted history-window reference so T creates a fresh view."""
        self.completed_history_window = None

    def _set_custom_as_of_view(self, _value: QDateTime) -> None:
        """Treat a picker edit as an explicit past/future view choice."""
        self.viewing_now = False
        self.refresh()

    def use_current_time_view(self) -> None:
        """Return from a fixed as-of view to the live current-time task list."""
        self.viewing_now = True
        self.as_of_input.blockSignals(True)
        self.as_of_input.setDateTime(QDateTime.currentDateTime())
        self.as_of_input.blockSignals(False)
        self.refresh()

    # --- Dragging a task row to reorder it -----------------------------------
    #
    # A task can be moved among the open tasks with the same parent: top-level
    # tasks among top-level tasks, subtasks among the subtasks of one task.
    # Dragging never changes a task's parent; the task form does that.

    def start_task_drag(self, row: TaskRow, pressed_at: QPoint) -> None:
        """Drag a row until the user drops it, then show the result."""
        self.dragged_task = row.task
        drag = QDrag(self)
        mime_data = QMimeData()
        mime_data.setData(TASK_DRAG_MIME_TYPE, b"")
        drag.setMimeData(mime_data)
        # The row itself follows the mouse, held where it was grabbed.
        drag.setPixmap(row.grab())
        drag.setHotSpot(pressed_at)
        try:
            # Returns when the mouse button is released, wherever that is.
            drag.exec(Qt.DropAction.MoveAction)
        finally:
            self.dragged_task = None
            self._hide_drop_line()
            if self._refresh_after_drag:
                self._refresh_after_drag = False
                self.refresh()

    def _task_rows(self) -> list[TaskRow]:
        """The task rows now in the list, top to bottom."""
        widgets = (self.task_layout.itemAt(index).widget() for index in range(self.task_layout.count()))
        return [widget for widget in widgets if isinstance(widget, TaskRow)]

    def task_drop_target(self, y: int) -> Optional[tuple[Optional[int], int, int]]:
        """Work out where the dragged task would go if dropped at height ``y``.

        Returns ``None`` when there is nowhere to move it to. Otherwise the
        id of the task it would be placed before (``None`` for after the last
        one), and where to draw the line that shows this: its vertical
        position and its left edge, both within the task container.
        """
        dragged = self.dragged_task
        if dragged is None:
            return None
        rows = self._task_rows()
        # The rows it can be placed next to. A repeating task can have
        # several rows; all of them move together, so none of them counts.
        sibling_indexes = [
            index
            for index, row in enumerate(rows)
            if row.task.is_active and row.task.parent_id == dragged.parent_id and row.task.id != dragged.id
        ]
        if not sibling_indexes:
            return None
        gap = self.task_layout.spacing() // 2
        # The row the mouse is above the middle of; the task lands before the
        # first sibling from there on. Rows in between are subtasks of an
        # earlier sibling, which stay with it.
        pointed_at = next((index for index, row in enumerate(rows) if y < row.geometry().center().y()), len(rows))
        before_index = next((index for index in sibling_indexes if index >= pointed_at), None)
        if before_index is not None:
            before_row = rows[before_index]
            return before_row.task.id, before_row.geometry().top() - gap - 1, before_row.geometry().left()
        # After the last sibling, which means below its subtasks. The dragged
        # task may itself be the last one listed.
        last_index = max(
            index
            for index, row in enumerate(rows)
            if row.task.is_active and row.task.parent_id == dragged.parent_id
        )
        level = rows[last_index].task.depth
        while last_index + 1 < len(rows) and rows[last_index + 1].task.depth > level:
            last_index += 1
        return None, rows[last_index].geometry().bottom() + gap, rows[sibling_indexes[-1]].geometry().left()

    def _task_drag_moved(self, y: int) -> bool:
        """Show where the dragged row would land; say whether it can be dropped."""
        # Near the top or bottom edge, scroll so that the rest of a long
        # list can be reached.
        bar = self.task_scroll.verticalScrollBar()
        y_in_view = y - bar.value()
        if y_in_view < DRAG_SCROLL_MARGIN:
            bar.setValue(bar.value() - DRAG_SCROLL_STEP)
        elif y_in_view > self.task_scroll.viewport().height() - DRAG_SCROLL_MARGIN:
            bar.setValue(bar.value() + DRAG_SCROLL_STEP)
        target = self.task_drop_target(y)
        if target is None:
            self._hide_drop_line()
            return False
        _before_id, line_y, line_left = target
        # The line starts at the indent of the rows it sits between, which
        # shows the level the task stays on.
        indent = (self.dragged_task.depth if self.dragged_task is not None else 0) * 24
        self.drop_line.setGeometry(
            line_left + indent, line_y, max(self.task_container.width() - 2 * line_left - indent, 24), 3
        )
        self.drop_line.raise_()
        self.drop_line.show()
        return True

    def _hide_drop_line(self) -> None:
        self.drop_line.hide()

    def _task_dropped(self, y: int) -> None:
        """Move the dragged task to where it was dropped."""
        dragged = self.dragged_task
        target = self.task_drop_target(y)
        self._hide_drop_line()
        if dragged is None or target is None:
            return
        try:
            self.store.move_task(dragged.id, target[0])
        except ValueError as error:
            QMessageBox.warning(self, "Could not move task", str(error))
        # The list is rebuilt when ``start_task_drag`` finishes.
        self._refresh_after_drag = True

    def _view_as_of_time(self) -> datetime:
        """Return the exact point in time represented by the active task view."""
        return utc_now() if self.viewing_now else TaskDialog._utc_value(self.as_of_input)

    def _visible_relationship_task_ids(self) -> set[int]:
        """Return active task IDs shown by the current view's filters.

        Store-level candidate methods enforce relationship safety; this helper
        adds the UI rule that dropdowns should only offer tasks the user can
        currently see.
        """
        recent_since = TaskDialog._utc_value(self.recent_since_input) if self.show_recent_input.isChecked() else None
        return {
            task.id
            for task in self.store.list_visible(
                self._view_as_of_time(),
                show_successors=self.show_successors_input.isChecked(),
                recent_closed_since=recent_since,
                low_energy=self.energy_filter,
                tag_ids=self.tag_filter,
            )
            if task.is_active
        }

    def _tag_for_key(self, key: int) -> object:
        """Return the tag a pressed key is the hotkey of, or ``_NO_TAG_HOTKEY``.

        The marker is needed because ``None`` is a real answer: untagged.
        Qt's codes for the letter and digit keys are their upper-case
        character codes, which is how hotkeys are stored.
        """
        if not (Qt.Key.Key_0 <= key <= Qt.Key.Key_9 or Qt.Key.Key_A <= key <= Qt.Key.Key_Z):
            return _NO_TAG_HOTKEY
        return self.tag_hotkeys.get(chr(key), _NO_TAG_HOTKEY)

    def toggle_tag_filter(self, tag_id: Optional[int]) -> None:
        """Show only one tag, or every tag again if it is already the only one.

        This is what a tag's hotkey does. It works like the L and H keys of
        the energy filter: the second press undoes the first.
        """
        self.tag_filter = None if self.tag_filter == {tag_id} else {tag_id}
        self.refresh()

    def _current_tags(self) -> list[Tag]:
        """Load the tags and bring the tag filter and its button up to date.

        Tags can disappear behind the filter's back (deleted, or removed by
        an undo), so the filter is trimmed to tags that still exist. A filter
        that then covers every tag is the same as no filter.
        """
        tags = self.store.list_tags()
        every_tag: set[Optional[int]] = {None, *(tag.id for tag in tags)}
        if self.tag_filter is not None:
            self.tag_filter &= every_tag
            if self.tag_filter == every_tag:
                self.tag_filter = None
        self.tag_hotkeys = self.store.tag_hotkeys()
        if self.tag_filter is None:
            self.tags_button.setText("Tags: all…")
        elif len(self.tag_filter) == 1:
            # Name the one tag shown, which is what a tag hotkey leads to.
            names = {tag.id: tag.name for tag in tags}
            only = names.get(next(iter(self.tag_filter)), UNTAGGED_NAME)
            shown_name = self.tags_button.fontMetrics().elidedText(
                only, Qt.TextElideMode.ElideRight, TAG_LABEL_MAXIMUM_WIDTH
            )
            self.tags_button.setText(f"Tags: {shown_name}…")
        else:
            self.tags_button.setText(f"Tags: {len(self.tag_filter)} of {len(every_tag)}…")
        return tags

    def open_tags(self) -> None:
        """Open the tag dialog, then apply the filter chosen in it."""
        dialog = TagsDialog(self, self.store, self.tag_filter)
        dialog.exec()
        self.tag_filter = dialog.shown_tag_ids()
        self.refresh()

    def set_task_tag(self, task: Task, tag_id: Optional[int]) -> None:
        """Tag the task of a row, or the single occurrence a row stands for."""
        try:
            self.store.set_tag(task.id, tag_id, occurrence_at=task.occurrence_at)
        except ValueError as error:
            QMessageBox.warning(self, "Could not change tag", str(error))
            return
        self.refresh()

    def show_tag_history(self, task: Task) -> None:
        """Show when and how the tag of a row's task (or occurrence) changed."""
        tag_names = {tag.id: tag.name for tag in self.store.list_tags()}
        dialog = TagHistoryDialog(
            self,
            task,
            tag_names.get(task.tag_id, UNTAGGED_NAME),
            self.store.tag_history(task.id, occurrence_at=task.occurrence_at),
        )
        dialog.exec()

    def _tag_for_new_task(self, related_task: Optional[Task]) -> Optional[int]:
        """Suggest a tag for a task being created.

        A subtask or successor starts with the tag of the task it was added
        from. Otherwise, when the list is filtered down to one tag, that tag
        is suggested so the new task does not vanish as soon as it is saved.
        """
        if related_task is not None:
            return related_task.tag_id
        if self.tag_filter is not None and len(self.tag_filter) == 1:
            return next(iter(self.tag_filter))
        return None

    def refresh(self) -> None:
        """Rebuild the list so every action reflects the current SQLite state."""
        if self.dragged_task is not None:
            # Rebuilding deletes every row, the one under the mouse included.
            # A timer may ask for that in the middle of a drag; wait.
            self._refresh_after_drag = True
            return
        while self.task_layout.count():
            item = self.task_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        point_in_time = self._view_as_of_time()
        recent_since = TaskDialog._utc_value(self.recent_since_input) if self.show_recent_input.isChecked() else None
        tags = self._current_tags()
        tasks = self.store.list_visible(
            point_in_time,
            show_successors=self.show_successors_input.isChecked(),
            recent_closed_since=recent_since,
            low_energy=self.energy_filter,
            tag_ids=self.tag_filter,
        )
        predecessor_titles: dict[int, str] = {}
        successor_titles: dict[int, list[str]] = {}
        if self.show_successors_input.isChecked():
            # The toggle makes otherwise blocked successors visible, so label
            # both ends of every displayed dependency to preserve its context.
            for task in tasks:
                if task.predecessor_id is None:
                    continue
                predecessor = self.store.get_task(task.predecessor_id)
                predecessor_titles[task.id] = predecessor.title
                successor_titles.setdefault(task.predecessor_id, []).append(task.title)
        if not tasks:
            empty = QLabel("Nothing to do right now.")
            # Keep the empty state present but visually quieter than task content.
            empty.setStyleSheet("color: #9aa0a6;")
            self.task_layout.addWidget(empty)
        else:
            for index, task in enumerate(tasks):
                self.task_layout.addWidget(
                    TaskRow(
                        task,
                        self.shift_held,
                        self.open_edit,
                        self.close_task,
                        self.dismiss_task,
                        self.open_create,
                        self.open_create_successor,
                        self.toggle_star,
                        predecessor_titles.get(task.id),
                        successor_titles.get(task.id),
                        task.occurrence_predecessor_at if self.show_successors_input.isChecked() else None,
                        tags=tags,
                        on_set_tag=self.set_task_tag,
                        on_show_tag_history=self.show_tag_history,
                        on_start_drag=self.start_task_drag,
                    )
                )
                # A parent reports active children hidden by their own defer
                # rules after its visible child block, as requested in PROMPT.
                next_depth = tasks[index + 1].depth if index + 1 < len(tasks) else -1
                if task.hidden_child_count and next_depth <= task.depth:
                    hidden = QLabel(f"{task.hidden_child_count} hidden subtask(s)")
                    hidden.setStyleSheet("color: #9aa0a6;")
                    hidden.setContentsMargins(34 + task.depth * 24, 0, 0, 4)
                    self.task_layout.addWidget(hidden)
        if abs((point_in_time - utc_now()).total_seconds()) < 60 and not self.show_recent_input.isChecked():
            self._schedule_next_refresh(point_in_time)
        else:
            self.refresh_timer.stop()

    def _schedule_next_refresh(self, point_in_time: datetime) -> None:
        """Wake the UI when the earliest currently deferred task becomes visible."""
        next_defer_at = self.store.next_deferred_at(point_in_time)
        if next_defer_at is None:
            self.refresh_timer.stop()
            return
        # Add a small cushion for event-loop scheduling and SQLite timestamp
        # precision, then cap the timer so a long defer remains interruptible.
        milliseconds = math.ceil((next_defer_at - point_in_time).total_seconds() * 1000) + 50
        self.refresh_timer.start(max(1_000, min(milliseconds, 21_600_000)))

    def _schedule_daily_star_reset(self) -> None:
        """Refresh task rows immediately after the next local midnight."""
        local_now = datetime.now().astimezone()
        next_midnight = local_midnight(local_now.date() + timedelta(days=1))
        milliseconds = math.ceil((next_midnight - local_now).total_seconds() * 1000) + 50
        self.star_reset_timer.start(max(1_000, milliseconds))

    def _reset_daily_stars(self) -> None:
        """Let the new local date render every daily star as an outline again."""
        self.refresh()
        self._schedule_daily_star_reset()

    def set_energy_filter(self, low_energy: Optional[bool]) -> None:
        """Choose the all, low-energy, or other-tasks home-screen view."""
        self.energy_filter = low_energy
        self.energy_filter_buttons[low_energy].setChecked(True)
        self.refresh()

    def toggle_energy_filter(self, low_energy: bool) -> None:
        """Select a hotkey's category, or clear it when pressed a second time."""
        self.set_energy_filter(None if self.energy_filter is low_energy else low_energy)

    def open_create(
        self,
        parent_task: Optional[Task] = None,
        *,
        predecessor_task: Optional[Task] = None,
        low_energy: bool = False,
    ) -> None:
        visible_ids = self._visible_relationship_task_ids()
        dialog = TaskDialog(
            self,
            parent_choices=[task for task in self.store.list_parent_candidates() if task.id in visible_ids],
            predecessor_choices=[task for task in self.store.list_predecessor_candidates() if task.id in visible_ids],
            selected_parent_id=parent_task.id if parent_task is not None else None,
            selected_predecessor_id=predecessor_task.id if predecessor_task is not None else None,
            low_energy=low_energy,
            tags=self.store.list_tags(),
            selected_tag_id=self._tag_for_new_task(parent_task or predecessor_task),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                title, notes, defer_at, interval_seconds, repeat_start_at, parent_id, predecessor_id, due_at, is_low_energy = dialog.values()
                tag_id = dialog.selected_tag_id()
                self.store.create_task(
                    title,
                    notes,
                    defer_at,
                    repeat_interval_seconds=interval_seconds,
                    repeat_start_at=repeat_start_at,
                    low_energy=is_low_energy,
                    parent_id=parent_id,
                    predecessor_id=predecessor_id,
                    due_at=due_at,
                    tag_id=None if isinstance(tag_id, Keep) else tag_id,
                )
            except ValueError as error:
                QMessageBox.warning(self, "Could not save task", str(error))
                return
            self.refresh()

    def open_create_successor(self, predecessor_task: Task) -> None:
        """Open a new-task dialog with the visible row chosen as its predecessor."""
        self.open_create(predecessor_task=predecessor_task)

    def open_edit(self, task: Task) -> None:
        visible_ids = self._visible_relationship_task_ids()
        dialog = TaskDialog(
            self,
            task,
            parent_choices=[candidate for candidate in self.store.list_parent_candidates(task.id) if candidate.id in visible_ids],
            predecessor_choices=[candidate for candidate in self.store.list_predecessor_candidates(task.id) if candidate.id in visible_ids],
            tags=self.store.list_tags(),
            # A row for a repeating task carries that occurrence's tag; the
            # form edits the series, so it starts from the series' default.
            selected_tag_id=self.store.get_task(task.id).tag_id,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if dialog.delete_series_requested:
                self.store.delete_task(task.id)
                self.refresh()
                return
            try:
                title, notes, defer_at, interval_seconds, repeat_start_at, parent_id, predecessor_id, due_at, is_low_energy = dialog.values()
                # Updating any virtual occurrence writes the shared series row,
                # so every occurrence reflects the edited title and schedule.
                self.store.update_task(
                    task.id,
                    title,
                    notes,
                    defer_at,
                    repeat_interval_seconds=interval_seconds,
                    repeat_start_at=repeat_start_at,
                    low_energy=is_low_energy,
                    parent_id=parent_id,
                    predecessor_id=predecessor_id,
                    due_at=due_at,
                    tag_id=dialog.selected_tag_id(),
                )
            except ValueError as error:
                QMessageBox.warning(self, "Could not save task", str(error))
                return
            self.refresh()

    def close_task(self, task: Task) -> None:
        """Handle a row's first button: Complete, or Delete while Shift is held."""
        try:
            if self.shift_held:
                if task.is_repeating and task.occurrence_at is not None:
                    self.store.delete_occurrence(task.id, task.occurrence_at)
                else:
                    self.store.delete_task(task.id)
            else:
                self.store.complete_task(task.id, occurrence_at=task.occurrence_at)
                self.play_check_off_sound()
                self.last_check_off_at = utc_now()
                self.image_prompt_used = False
        except ValueError as error:
            self._warn_could_not_close(error)
            return
        self.refresh()

    def dismiss_task(self, task: Task) -> None:
        """Handle a row's second button: Already done, or Won't do with Shift.

        Already done checks the task off like Complete but without ceremony:
        no sound, and no calming-image offer. Won't do closes the task the way
        Delete does. The store records which button was used in both cases.
        On a repeating task either one acts on the single occurrence shown.
        """
        try:
            if self.shift_held:
                if task.is_repeating and task.occurrence_at is not None:
                    self.store.delete_occurrence(task.id, task.occurrence_at, wont_do=True)
                else:
                    self.store.delete_task(task.id, wont_do=True)
            else:
                self.store.complete_task(task.id, occurrence_at=task.occurrence_at, already_done=True)
        except ValueError as error:
            self._warn_could_not_close(error)
            return
        self.refresh()

    def _warn_could_not_close(self, error: ValueError) -> None:
        """Explain a refused close, such as a parent with open subtasks."""
        QMessageBox.warning(self, "Could not close task", str(error))

    def toggle_star(self, task: Task) -> None:
        """Toggle this task or recurring occurrence's star for the current day."""
        self.store.toggle_star(task.id, occurrence_at=task.occurrence_at)
        self.refresh()

    def closeEvent(self, event: QEvent) -> None:  # noqa: N802 (Qt naming convention)
        # Stop listening for shortcuts first: the filter is installed on the
        # whole application and would otherwise keep acting on key presses
        # for a window whose database is closed.
        QApplication.instance().removeEventFilter(self)  # type: ignore[union-attr]
        self.store.close()
        super().closeEvent(event)


def startup_database(argument: Optional[str], settings: Optional[QSettings]) -> tuple[Path, Optional[str]]:
    """Decide which database a launch opens.

    A path given on the command line wins for that launch and is not
    remembered. Otherwise the database last picked in the window is used, and
    before any pick, ``spoonfeed.db`` in the current directory.

    Returns the path and, when the remembered database cannot be used, a
    message telling the user why the default was opened instead.
    """
    if argument:
        return Path(argument), None
    remembered = settings.value(DATABASE_SETTING) if settings is not None else None
    if not remembered:
        return DEFAULT_DATABASE_PATH, None
    remembered_path = Path(str(remembered))
    # A missing file is reported rather than recreated: an empty list in place
    # of one's tasks would look like data loss.
    problem = None if remembered_path.is_file() else f"{remembered_path} was not found."
    if problem is None:
        try:
            check_database_file(remembered_path)
        except ValueError as error:
            problem = str(error)
    if problem is None:
        return remembered_path, None
    notice = (
        f"The database used last time could not be opened.\n\n{problem}\n\n"
        f"Opening {DEFAULT_DATABASE_PATH} instead. Use the Database button to choose another."
    )
    return DEFAULT_DATABASE_PATH, notice


def run(arguments: Optional[list[str]] = None, settings: Optional[QSettings] = None) -> int:
    """Start Spoonfeed's native event loop and return its exit status.

    ``arguments`` is the command line, program name first; it defaults to the
    process's own. Its one optional argument is the database to open for this
    launch. ``settings`` defaults to the user's stored Spoonfeed settings.
    Both exist so that tests can start the app without touching either.
    """
    application = QApplication.instance() or QApplication(sys.argv)
    # QSettings files the remembered database under these names.
    application.setOrganizationName("Spoonfeed")
    application.setApplicationName("Spoonfeed")
    parser = argparse.ArgumentParser(prog="app.py", description="Spoonfeed task manager")
    parser.add_argument(
        "database",
        nargs="?",
        help="database file to open for this launch (default: the one chosen last time, else spoonfeed.db)",
    )
    # Qt has already removed the options it understands from its own list.
    command_line = application.arguments() if arguments is None else arguments
    options = parser.parse_args(command_line[1:])
    if settings is None:
        settings = QSettings()
    database_path, notice = startup_database(options.database, settings)
    try:
        check_database_file(database_path)
        window = SpoonfeedWindow(database_path, settings)
    except (ValueError, sqlite3.Error) as error:
        QMessageBox.critical(None, "Could not open database", str(error))
        return 2
    window.show()
    if notice is not None:
        QMessageBox.warning(window, "Could not open the last database", notice)
    return application.exec()

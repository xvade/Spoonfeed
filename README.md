# Spoonfeed

Spoonfeed is a local-first native task manager written in Python, meant both
for day-to-day tasks and for long-running projects. Tasks can be deferred,
repeated, nested as subtasks, queued behind a predecessor and given a due date.
Completed and deleted tasks stay in the SQLite database as history. The
interface uses Qt's native desktop windows and controls.

## Run it

Spoonfeed needs Python 3.10 to 3.14, the range the pinned PySide6 release
supports. Create an isolated virtual environment with such an interpreter and
install the native GUI dependency:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

This opens Spoonfeed as a native desktop window and creates `spoonfeed.db` if
it does not already exist. The database path is relative to the directory the
command is run from, so run it from the project root, as above, to keep using
the same database. The file is intentionally ignored by Git because it contains
local task data.

The `hero.m4a` in the project root plays whenever a task is completed; replace
the file to change the sound, or remove it for silence.
Place calming images in the ignored `.images/` directory. For one minute after
a check-off, press `D` once to choose whether to display a random image. The
shortcut remains available even when focus changes as the completed row
disappears. Confirming displays an image only 20% of the time. Any key closes
the image window, which also closes automatically after one minute.

The `+1 hour` and Shift-held `Next midnight` defer actions are calculated from
the active **View as of** time. In the live `Now` view, that reference is the
current time. On repeating tasks, they move only the selected occurrence's
display time; they do not shift the series schedule.

Repeating occurrences are sequential by default: the next occurrence appears
after its preceding occurrence is checked off. **Show successor tasks** reveals
later blocked occurrences and marks their previous-occurrence dependency.

Each active task has a daily star on its left. Click its outline to fill it
yellow; stars reset at the next local midnight. Repeating occurrences have
independent stars.

Mark a task **Low energy** in its form to give it a gentle blue tint. The
three-way **Energy** control filters the home view between all tasks, low-energy
tasks, and other tasks.

When **Show successor tasks** is enabled, dependency cues show a successor's
predecessor (`after: …`) and the successors a task unlocks (`unlocks: …`).

Parent and predecessor dropdowns only offer tasks currently visible under the
active view and its filters.

Click **Checked off since**, or press `T`, to open a separate completed-task
history window. It defaults to the previous local midnight and never includes
deleted tasks. Press Escape to close it.

## Migrate `old.db`

To create a current-format copy of the legacy database without modifying the
source, run:

```sh
.venv/bin/python scripts/migrate_old_db.py old.db spoonfeed-migrated.db
```

The converter preserves task IDs, names, creation/display/due times, checked
state, and repeat schedules. It carries any unsupported legacy metadata into
notes. Legacy checked-off tasks do not include a check-off timestamp, so their
legacy display time becomes the completion timestamp. Review the six migrated
repeat intervals if their old application used a different time unit.

## Current interaction model

- Press `N`, or click **New task**, to open the task form. Press Return while
  entering the task name to save it.
- Press `M` to open a new task form with **Low energy task** already selected.
- Press `L` to show only low-energy tasks, or press it again to return to all
  tasks. `H` similarly switches to—and clears—the non-low-energy task filter.
- Press `T`, or click **Checked off since**, to open the completed-task history
  window. Adjust its datetime to change the lower bound.
- The main list contains active tasks whose defer time has passed, ordered by
  creation time, with subtasks indented under their parent. A task waiting on
  an open predecessor stays out of the list.
- Double-click a task to edit its name, notes, low-energy flag, visibility
  time, repeat schedule, parent, predecessor, or due date.
- **Complete** stores a completion timestamp and removes the task from the
  default list. Hold Shift to turn it into **Delete**, which instead stores a
  deletion timestamp.
- **+1 hour** defers the task by an hour. Hold Shift to make it defer until the
  next local midnight.
- In the task form, select **Repeat task** to set an interval and repeat start.
  Occurrences appear one at a time: the next one shows once it is due and the
  one before it has been completed or deleted. Completing or Shift-deleting an
  occurrence affects only that occurrence. Editing any occurrence changes the
  shared series, and its edit dialog provides **Delete entire series** when
  needed.
- Choose a **Parent task** to make a nested subtask. Parents cannot be completed
  or deleted until all descendants are closed; hidden active children are shown
  as a count below the visible child block.
- Hold Shift to change a task row's **Add subtask** action into **Add successor**,
  which opens the form with that task already selected as predecessor.
- Choose a **Predecessor task** to keep a task hidden until that predecessor is
  completed or deleted. Spoonfeed rejects dependency cycles and parent-conflicting
  dependencies.
- Use Cmd+Z / Cmd+Shift+Z (or Ctrl equivalents) to undo and redo task changes
  during the current application session.
- The view bar lets you inspect a past or future point, reveal successor tasks,
  include recently completed/deleted tasks from a chosen time, and switch among
  all, low-energy, or non-low-energy tasks.
- Enable **Set due date** in the task form to prevent any defer action that
  would hide the task—or an affected subtask or successor—at/after its deadline.
  Completed and deleted related tasks do not block deferral. Active related
  deadlines still apply when you change the task's own due date.

All timestamps are stored in UTC, while the native form accepts and shows local
time.

## Development

Run the test suite with:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

The window tests select Qt's `offscreen` platform themselves, so the suite also
runs on a machine without a display.

GitHub Actions runs the same command on macOS and Linux for every pull request
and every push to `main`; the workflow is
[`.github/workflows/tests.yml`](.github/workflows/tests.yml).

The storage boundary is in `spoonfeed/store.py`; `spoonfeed/native.py` owns the
Qt widgets and should be extended instead of issuing SQLite statements from an
interface directly. See [`TODO.md`](TODO.md) for follow-up and maintenance notes.

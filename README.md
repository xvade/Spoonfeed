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

This opens Spoonfeed as a native desktop window.

### Choosing the database

All tasks live in one SQLite file. Which file is open is shown in the window
title, and the **Database** button's tooltip gives its full path.

- Until you choose one, Spoonfeed uses `spoonfeed.db` in the directory the
  command is run from, creating it if needed. Run from the project root, as
  above, to keep using the same file. Git ignores it because it holds local
  task data.
- **Database → Open database…** switches to an existing Spoonfeed database, and
  **Database → New database…** creates an empty one under a name you give.
  Either choice is remembered and used at the next launch, wherever the app is
  started from. If the remembered file has gone missing, Spoonfeed says so and
  opens the default instead of quietly starting an empty database.
- `.venv/bin/python app.py path/to/tasks.db` opens that file for one launch
  without changing what is remembered.

Spoonfeed only opens files that are new, empty, or already Spoonfeed databases,
and it never replaces an existing file. Undo history does not carry over when
you switch databases.

The `hero.m4a` in the project root plays whenever a task is completed; replace
the file to change the sound, or remove it for silence.
Place calming images in the ignored `.images/` directory. For one minute after
a check-off, press `D` once to choose whether to display a random image. The
shortcut remains available even when focus changes as the completed row
disappears. Confirming displays an image only 20% of the time. Any key closes
the image window, which also closes automatically after one minute.

Each task row has a second closing button next to **Complete**. **Already
done** is for a task that turns out to be finished already: it checks the task
off just as **Complete** does, but quietly, with no sound and no image offer.
While Shift is held the button reads **Won't do** and closes the task as
something you decided against; such a task is hidden like a deleted one but is
recorded, and labelled, as "won't do". On a repeating task both act on the one
occurrence shown. Spoonfeed keeps a record of which button closed each task.

To postpone a task, edit its **Show after** time. (Earlier versions had
`+1 hour` and `Next midnight` row buttons for this; they were removed.)

Repeating occurrences are sequential by default: the next occurrence appears
after its preceding occurrence is checked off. **Show successor tasks** reveals
later blocked occurrences and marks their previous-occurrence dependency.

Each active task has a daily star on its left. Click its outline to fill it
yellow; stars reset at the next local midnight. Repeating occurrences have
independent stars.

Mark a task **Low energy** in its form to give it a gentle blue tint. The
three-way **Energy** control filters the home view between all tasks, low-energy
tasks, and other tasks.

### Tags

Every task has exactly one tag. A task you have not tagged is **Untagged**,
which counts as a tag of its own.

- The **Tags** button in the view bar opens the tag list. Type a name and press
  Return (or **Add tag**) to create a tag; select one and press **Delete tag**
  to remove it. Tasks that had a deleted tag become untagged.
- Once at least one tag exists, each task row shows its tag. Click it to pick
  another. The task form has a **Tag** field as well.
- A repeating task has a default tag, set in its form, which every occurrence
  starts with. Changing the tag on an occurrence's row changes that occurrence
  only.
- In the tag list, untick the tags you do not want to see. The button then
  reads, for example, "Tags: 2 of 5". **Show all** ticks everything again.
- A task hidden by the filter takes its subtasks with it, at every level and
  whatever their own tags.
- A due date outranks the filter: an open task whose due date has arrived is
  shown whatever its tag, and whatever its parent's tag. If its parent is
  hidden, it is listed as a top-level task until the parent is shown again.
- Drag tags in the tag list to put them in any order; the task rows' tag
  menus and the task form list them in the same order. **Untagged** stays
  first. Until you move one, tags are in alphabetical order; a tag made after
  that is added at the end.
- A tag can have a hotkey. In the tag list, select a tag (**Untagged**
  included) and type a letter or digit in the **Hotkey** field; empty the
  field to remove it. In the task list, pressing that key shows only that tag,
  and the button reads, for example, "Tags: Work". Pressing the same key
  again shows all tags. The keys Spoonfeed already uses (`N`, `M`, `L`, `H`,
  `T` and `D`) cannot be tag hotkeys, and two tags cannot share a key.
- A subtask or successor added from a row starts with that row's tag. With
  exactly one tag ticked, a new task starts with that tag.
- Spoonfeed keeps a tag history for every task: each time a task's tag
  changes, it records when, from which tag and to which tag, and whether the
  change happened because the tag was deleted. Choose **Tag history…** at the
  bottom of a row's tag menu to read it. A repeating occurrence shows the
  changes of the series' default that it inherited, marked "series default",
  followed by its own. Undoing a tag change removes its entry.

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
- Press a tag's hotkey to show only that tag, or press it again to return to
  all tags. Hotkeys are assigned in the tag list (see Tags above).
- Press `T`, or click **Checked off since**, to open the completed-task history
  window. Adjust its datetime to change the lower bound.
- The main list contains active tasks whose defer time has passed, ordered by
  creation time, with subtasks indented under their parent. A task waiting on
  an open predecessor stays out of the list.
- Drag a task up or down to reorder it; a line shows where it will land. Start
  the drag anywhere on the row except on a button. A task moves among the
  tasks on its own level: top-level tasks among each other, subtasks among
  the subtasks of the same task, so dragging never changes a task's parent
  (the task form does that). A parent takes its subtasks along, and all the
  occurrences of a repeating task move together. New tasks are added at the
  end. Undo (Cmd+Z) takes a move back.
- Double-click a task to edit its name, notes, low-energy flag, visibility
  time, repeat schedule, parent, predecessor, or due date.
- **Complete** stores a completion timestamp and removes the task from the
  default list. Hold Shift to turn it into **Delete**, which instead stores a
  deletion timestamp.
- **Already done** checks a task off without the sound or the image offer.
  Hold Shift to turn it into **Won't do**, which closes the task as one you
  chose not to do. Neither can close a parent that still has open subtasks.
- Holding Shift only changes what the row buttons say; they keep their size
  and position.
- The task list never scrolls sideways. A name too long for the window is cut
  short with "…"; hover over it to read the whole name.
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
  include recently completed, deleted or won't-do tasks from a chosen time,
  switch among all, low-energy, or non-low-energy tasks, and choose which tags
  to show.
- Enable **Set due date** in the task form to prevent any **Show after** time
  that would hide the task—or an affected subtask or successor—at/after its
  deadline.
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

# Spoonfeed handoff notes

## What has been built

Newest first at the top, then roughly in the order the features were added.

- Fixed times picked across a daylight-saving change being stored an hour
  off (found 2026-12-31 when xvade asked whether due and defer dates work
  across DST). Every date field in the window (defer, due, repeat start,
  "View as of", both "since" fields) is read by `TaskDialog._utc_value`,
  which took the wall-clock time and attached *today's* UTC offset. A due
  date of 09:00 in July set in January was therefore stored, and shown from
  then on, as 10:00. It now asks Qt for the moment in time, which uses the
  time zone's rules for the date picked. `local_midnight` replaces the same
  mistake in the two places that work out a local midnight (the default of
  "Checked off since" and the timer that resets daily stars).
  - Times were always stored in UTC and compared in UTC, and shown with the
    right offset for their own date; only the way in was wrong.
  - Tasks saved with the old code keep the time they were stored with, which
    is the time the window has been showing for them. Nothing is rewritten.
  - The tests change the process's time zone (`TZ` and `time.tzset`), so
    they check this on CI, which runs in UTC.
- A repeating occurrence's row now says just "repeats" (it used to add the
  occurrence's time, which moved to the tooltip), and that text is lighter in
  a dark theme, as xvade asked on 2026-12-31. `quiet_text_style` in
  `native.py` picks the colour: the palette's mid grey in a light theme, as
  before, and a blend of text and background colour in a dark one, where mid
  grey is nearly invisible. The "occurrence · time" text in the checked-off
  history window uses it too. Other dim row text ("notes", "after: ...",
  "completed") still has fixed colours chosen for a light theme.
- Added drag-to-reorder for tasks and tags, as xvade asked on 2026-12-31.
  - Storage: a nullable `position` column on `tasks` and on `tags`, added by
    in-place migration. It stays NULL until something is dragged, and NULL
    sorts after every position, in the old order (creation time for tasks,
    name for tags). So nothing changes in a database until its user drags,
    and whatever is created afterwards goes to the end.
  - Tasks: `TaskStore.move_task(task_id, before_task_id=None)` reorders a
    task among the open tasks with the same parent and renumbers all of
    them. It never changes a parent. `TaskStore._sibling_order` is the one
    sort key, used by `_order_visible_tasks` and by `move_task`. A task given
    another parent in the form loses its position (`update_task`).
  - Tags: `TaskStore.reorder_tags(tag_ids)`; `list_tags` returns that order.
  - Both are undo steps; a move that changes nothing is not.
  - Tags dialog: the list uses Qt's built-in internal move. `save_tag_order`
    runs after each move and puts "Untagged" back on top if needed.
  - Task list: rows are plain widgets, not an item view, so the drag is done
    by hand in `native.py`. `TaskRow` starts it (mouse press, then movement
    past Qt's drag distance); `SpoonfeedWindow.start_task_drag` runs the
    `QDrag`; `TaskListContainer` receives the drop; `task_drop_target` turns
    a mouse height into "before which task" and where to draw `drop_line`.
    `refresh()` does nothing while a drag is under way and runs when it ends,
    because rebuilding the list deletes the row being dragged.
  - Not done: dragging a task onto another to make it a subtask, dragging
    closed tasks, and moving "Untagged" in the tag list.
  - Unverified by eye: the drag was only run in tests, where the `QDrag`
    itself is replaced by a stand-in. How it looks and feels on the Mac
    (the picture following the mouse, the line, scrolling near the edges)
    needs a human to try it.
- The tag filter now hides the subtasks of a task it hides, as xvade asked on
  2026-12-31. Before, each task was judged by its own tag alone, so a subtask
  with a shown tag stayed behind, indented under nothing.
  - `TaskStore._apply_tag_filter`: a task is hidden when its own tag is not
    shown or its parent is hidden by the filter. This applies to recently
    closed tasks as well.
  - A due task is still never hidden. If its parent is hidden, its `depth` is
    reduced so that it is listed at the left margin (its own subtasks follow
    it); otherwise the row would be drawn as a subtask of the unrelated task
    above it. Its subtasks are judged by their own tags again.
  - A parent's "N hidden subtask(s)" line still counts only subtasks hidden
    by deferral or a predecessor, not ones hidden by the tag filter.
- Added tag hotkeys, as xvade asked on 2026-12-31: each tag can be given a
  key that switches the task list to a filter of that tag alone.
  - Stored in the database, so they travel with it: column `tags.hotkey`
    (added by in-place migration), and for "untagged", which has no row in
    `tags`, the row `untagged_hotkey` in the new `settings` table.
  - `TaskStore.set_tag_hotkey(tag_id, hotkey)` and `tag_hotkeys()`. A hotkey
    is one of A-Z or 0-9, stored in upper case, and belongs to one tag at a
    time. Both tables are in the undo snapshots, so assigning a hotkey is an
    undo step like creating a tag is.
  - Assigning: the **Hotkey** field in `TagsDialog` acts on the highlighted
    tag as soon as a character is typed. `RESERVED_HOTKEYS` in `native.py`
    lists the keys the main window already uses; the dialog refuses those.
    Add to that list when the window gains a new single-key shortcut.
  - Using: `SpoonfeedWindow.eventFilter` calls `toggle_tag_filter`. Pressing
    the key of the only tag shown goes back to all tags, as L and H do for
    the energy filter. Ignored while typing in a field, while a dialog is
    open, and with Cmd/Ctrl/Alt held.
  - The tags button names the tag when exactly one is shown ("Tags: Work…").
  - `SpoonfeedWindow.closeEvent` now removes the window's application-wide
    event filter. Without that, windows closed earlier in a test run kept
    reacting to key presses with a closed database.
- Added a tag history, as xvade asked on 2026-12-31: every change of a task's
  tag is recorded with its time, the tag before and the tag after.
  - Table `tag_changes`, one row per change, written in the same transaction
    as the change by `set_tag`, `update_task` and `delete_tag`. Rows are never
    edited afterwards, except that the id of a deleted tag is cleared; the
    tag's name is stored in the row for that reason (SQLite reuses freed ids).
  - `cause` says whether the user assigned the tag (`TAG_ASSIGNED`) or the
    tag was deleted from under the task (`TAG_DELETED`).
  - Only changes are recorded. Creating a task with a tag is not one: the
    first tag is the "from" of the oldest entry, or the current tag if there
    is none. Picking the tag a task already has records nothing.
  - `TaskStore.tag_history(task_id, occurrence_at=...)` reads it. For one
    repeating occurrence it returns the series-default changes made before
    the occurrence was tagged on its own, then the occurrence's own changes.
    To keep that exact, `set_tag` no longer stores an occurrence tag when the
    chosen tag is the one the occurrence already shows.
  - The table is part of the undo snapshots, so undoing a tag change removes
    its entry and redoing brings it back.
  - Viewing: **Tag history…** in a row's tag menu opens `TagHistoryDialog`.
    Closed tasks have a history too, but no row menu to open it from yet.
- Added the tagging system xvade asked for on 2026-12-31: tags can be created
  and deleted, every task has exactly one tag, repeating occurrences are tagged
  separately from a series default, and the list can be filtered by a set of
  tags.
  - Storage: a `tags` table, `tasks.tag_id` (for a series: the default), and
    `occurrence_tags` for occurrences tagged on their own. "Untagged" is
    `NULL`, not a row, so it cannot be deleted and needs no migration.
  - `TaskStore.create_tag`, `delete_tag`, `list_tags` and `set_tag`;
    `create_task` and `update_task` take `tag_id` (`update_task` leaves the
    tag alone when given `KEEP`, since `None` means untagged). All of it goes
    through undo/redo, whose table list is now `_SNAPSHOT_TABLES`.
  - Filter: `list_visible(tag_ids=...)`. It is applied the way the energy
    filter is, after the list is built, so a subtask stays visible when its
    parent is filtered out.
  - Interface: `TagsDialog` (create, delete, choose what is shown) behind the
    view bar's **Tags** button; a tag menu on each row (`task-tag`); a tag
    field in `TaskDialog`. Rows and the form show tag controls only once a
    tag exists.
  - Decisions made while building, to confirm with xvade:
    - Deleting a tag makes its tasks untagged, closed tasks and individually
      tagged occurrences included.
    - "Overridden by due dates" is read as: an open task whose due date has
      arrived is shown whatever its tag. A due date still in the future does
      not exempt a task. The energy filter has no such exemption and was not
      changed.
    - An occurrence that was never tagged on its own follows the series'
      default, also when the default changes later.
    - The tag filter lasts for the session and is not remembered.
  - Not done: renaming tags, showing tags in the **Checked off since**
    window, and more than one tag per task (the request says that may come).
- The user can choose the database file, as xvade asked on 2026-12-31.
  - The header's **Database** button has **Open database…** and **New
    database…**. Both end in `SpoonfeedWindow.open_database`, which swaps the
    window's `TaskStore` only after the new file has opened.
  - The choice is remembered with `QSettings` (key `database/path`, an absolute
    path). `startup_database` picks the file for a launch: command-line
    argument, else the remembered file, else `spoonfeed.db` in the working
    directory. A command-line path is not remembered.
  - `check_database_file` in `spoonfeed/store.py` runs before any file the
    user names is opened, because opening creates tables and adds columns. It
    reads only, and refuses files that are neither empty nor Spoonfeed's.
  - `SpoonfeedWindow` takes the settings object as an argument and `run` takes
    the command line, so tests use a temporary settings file and never the
    user's own.
  - Not done: a way to forget the remembered database other than opening
    another one, and a list of recently used databases.
- Replaced the row's defer button (**+1 hour** / **Next midnight**) with
  **Already done** / **Won't do**, as xvade asked on 2026-12-31. This departs
  from `PROMPT.md`, which asks for the defer buttons; a task is now postponed
  only through **Show after** in its edit dialog.
  - **Already done** is a completion without the sound and image offer.
    **Won't do** (Shift) closes a task the way Delete does. Both are handled by
    `SpoonfeedWindow.dismiss_task`.
  - The store records the button: `tasks.already_done` and `tasks.wont_do`,
    plus the same flags on `completed_occurrences` and `deleted_occurrences`
    for single repeating occurrences. A won't-do task has `deleted_at` set, so
    every existing "is it closed" rule applies unchanged; the flag only tells
    it apart. Older databases gain the columns on open. Only the recently
    closed view shows the difference so far (a "won't do" label).
  - `TaskStore.defer_task` and the `deferred_occurrences` table are still
    there and still honoured when listing, but no button calls `defer_task`
    any more. A repeating occurrence can therefore no longer be postponed on
    its own from the interface. Remove them or give them a new entry point
    once it is clear which is wanted.
  - Complete/Delete and the new button now show a warning when the store
    refuses a close (a parent with open subtasks). Before, the error from
    Complete/Delete went unreported.
- Row buttons are built by `two_label_button`, which fixes each button's width
  to the wider of its normal and Shift labels, so holding Shift rewords them in
  place.
- The task list and the history window can no longer scroll sideways.
  `use_viewport_width` makes the list exactly as wide as its viewport, and
  `ElidedLabel` (task names and dependency cues) cuts text short with "…"
  instead of forcing the row wider. A row that still cannot fit, such as one
  nested dozens of levels deep in a narrow window, is clipped at the right.
- Fixed rescheduled overdue tasks being blocked from deferral by expired due
  dates on completed/deleted subtasks or successors. Both **+1 hour** and manual
  display-time edits now ignore closed relatives; the task's own deadline and
  active related deadlines still apply. Button refusals now show a native
  warning, matching the edit dialog. Storage and offscreen UI regressions cover
  the reschedule/defer sequence and continued active-deadline enforcement.
- The app is a native PySide6 (Qt) desktop application launched by `app.py`.
  The dependency is pinned in `requirements.txt` and installed into the local
  `.venv`.
- Added SQLite persistence. The `tasks` table holds one row per task or
  repeating series; `completed_occurrences`, `deleted_occurrences`,
  `deferred_occurrences` and `daily_task_stars` hold per-occurrence and per-day
  state. `TaskStore._create_schema` is the reference and adds missing columns
  to older databases in place.
- Implemented the priority-one daily flow: create (including `N`), visible task
  list ordered by creation time, double-click editing, complete/delete status,
  notes, and both defer shortcuts.
- Added repeating tasks backed by one series row plus virtual occurrences.
  Completing, Shift-deleting or deferring acts on one occurrence; editing, and
  **Delete entire series** in the edit dialog, act on the whole series. (The
  later entries below describe how the per-occurrence actions were introduced.)
- Added nested subtasks with parent selection and quick creation from a task
  row. The store prevents cycles and repeating-task relationships, hides a child
  with its hidden parent, and blocks parent closure while descendants are open.
- Added predecessor selection and database validation for dependency cycles and
  parent/successor conflicts. A task stays hidden until its predecessor closes.
- The Show successor tasks view now labels both sides of each visible
  dependency: successor rows identify the predecessor they follow and
  predecessor rows list the tasks they unlock.
- Parent and predecessor dropdowns now intersect their safe candidates with
  the tasks visible in the current as-of view and active filters.
- Added the Checked off since history window, opened by its header button or
  `T`. It defaults to the previous local midnight, filters out deleted tasks,
  includes completed recurring occurrences, and closes with Escape.
- Added in-session undo/redo snapshots for task mutations, including recurring
  occurrence completions, bound to Cmd/Ctrl+Z and Cmd/Ctrl+Shift+Z.
- Added an as-of view bar with successor and recently closed filters, plus due
  dates with recursive deadline validation for parent-child and dependency paths.
- Added lifecycle tests in `tests/test_store.py`, offscreen native GUI tests in
  `tests/test_native.py`, and a runnable README.
- Added `scripts/migrate_old_db.py`, a non-destructive converter from the
  legacy `old.db` task schema to Spoonfeed's current SQLite format.
- Added optional completion audio: a root-level `hero.m4a` plays after a task
  is successfully checked off (but never after deletion).
- Defer actions now use the active View as of timestamp: `+1 hour` adds an
  hour to it, while Shift-held Next midnight finds the following local midnight
  after it. The live Now view continues to use the current time. (These row
  buttons were later removed; see the first entry.)
- Repeating-task defer actions now persist a display-time override only for the
  selected occurrence. The series start and interval remain unchanged, and the
  override participates in undo/redo and refresh scheduling. (Stored overrides
  still apply, but the buttons that created them were later removed.)
- Consecutive repeating occurrences now form an implicit predecessor chain:
  only the next incomplete occurrence shows normally; Show successor tasks
  reveals later occurrences and marks their previous-occurrence dependency.
- Shift-delete now removes only the selected repeating occurrence and unblocks
  the next one. The recurring-task edit dialog has **Delete entire series** for
  the separate full-series action; occurrence deletions support undo/redo and
  appear in the recently-closed view.
- Holding Shift now changes the regular-task row action from **Add subtask** to
  **Add successor**, preselecting that row as the new task's predecessor.
- Added daily stars at the left of active task rows. A click changes an outline
  to yellow for the current local date; a midnight timer refreshes the UI to
  reset them, and repeating occurrences keep independent star state.
- Added durable low-energy task metadata. The native task form can create or
  edit it, rows receive a subtle blue tint, and the three-way home-screen
  energy control (with `L`/`H` toggles and `M` quick-create) filters it.
- Added an optional post-completion calming-image flow. `.images/` is ignored;
  for one minute after a check-off, `D` offers one random image and works only
  once until the next check-off. The image window closes on any keypress or
  after one minute. The app-level key route also works if focus changes as the
  completed row disappears. Closing an image clears its tracked window object,
  which prevents a prior viewer from blocking the next completion's `D` prompt.
  Confirming the prompt displays an image with a 20% probability.

## Next work

Every feature from `PROMPT.md` is implemented. Keep future work focused on UX
polish, migrations, and expanded test scenarios rather than changing the
established task rules.

Everything xvade requested on 2026-12-31 is done; see the top of this file.

Known follow-ups found while reading the code, none of them started:

- [ ] Repeating tasks count in fixed lengths of time: "every 1 days" is every
  86,400 seconds from the start time. Across a daylight-saving change the
  occurrences therefore move by an hour on the clock (a 09:00 daily task
  started in winter turns up at 10:00 in summer). Whether "days" should mean
  "the same time on the clock each day" is xvade's decision; asked
  2026-12-31, not yet answered. It would change `occurrence_index` and the
  gap arithmetic in `_visible_occurrences`, which rely on a fixed interval.

- [ ] Undo/redo stores a full copy of every table for each change
  (`TaskStore._snapshot`), so memory use grows with the number of changes made
  in a session times the size of the database. Record a per-change diff, or
  cap the history.
- [ ] Toggling a daily star is not an undo step of its own, yet stars are part
  of each snapshot, so undoing an earlier change also reverts stars toggled
  since. Either record the toggle or leave stars out of snapshots.
- [ ] Before the user has picked a database, `spoonfeed.db` is still opened
  relative to the working directory (`DEFAULT_DATABASE_PATH` in
  `spoonfeed/native.py`), so launching from another folder silently starts an
  empty database there. A picked database is remembered by absolute path and
  does not have this problem. Consider resolving the default next to `app.py`
  or in a per-user data directory, and decide how an existing file is found.
- [ ] A **View as of** time in the past hides repeating occurrences that were
  completed after that time: `_visible_occurrences` honours the time of an
  occurrence's deletion but not of its completion. Ordinary tasks honour both.
- [ ] **Show recently closed since** lists deleted repeating occurrences but
  not completed ones; those appear only in the **Checked off since** window.
- [ ] When every tag in the tag filter disappears (the one tag being shown is
  deleted, or its creation is undone), the filter is left empty rather than
  dropped (`SpoonfeedWindow._current_tags`), so the list shows only due tasks
  and the button reads "Tags: 0 of N…". Tag hotkeys make a one-tag filter
  common, so this is easier to run into than before. Probably the filter
  should go back to "all" in that case.

## How repeating occurrences are computed

- `TaskStore._visible_occurrences` numbers a series' due occurrences from 0
  and turns the stored completed/deleted rows into sorted indexes
  (`occurrence_index`, with its answers remembered per series in
  `_ScheduleIndexes` because they depend only on the schedule). The open
  occurrences are the gaps between those
  indexes: the list shows the first of each gap, and **Show successor tasks**
  shows every one. Nothing visits each occurrence since the series began, so
  the cost follows the number of stored rows and of rows shown, not the age of
  the series or the length of its interval.
- This replaced a loop over every occurrence from the series start. The rules
  did not change: `walk_every_occurrence` in `tests/test_store.py` is that loop
  kept as a reference, and a randomized test compares it with the store.
- Still proportional to its output: **Show successor tasks** lists every open
  occurrence, so a short-interval series that was left untouched for a long
  time produces a very long list there. Changing that would change what the
  view shows, so it was left alone.

## Useful implementation details

- `TaskStore.list_visible(now)` is the source of truth for what the main list
  shows. Its timestamp argument drives the **View as of** picker, and its
  keyword arguments carry the view bar's successor, recently-closed and energy
  filters.
- Records are soft-closed: completed/deleted tasks are retained and only hidden
  by the default query. No destructive SQL delete is used.
- Timestamp text is ISO-8601 UTC so SQLite's lexical ordering remains
  chronological. `TaskDialog` converts to and from local time for people.
- Repeating series are not expanded into future database rows. `TaskStore`
  materializes due virtual occurrences and stores a row only for an occurrence
  that was completed, deleted or given its own display time (one table each);
  this keeps a series finite in SQLite while preserving its infinite-task
  behavior.
- The native window uses a one-shot timer for the earliest deferred active task
  so it refreshes when that task becomes eligible to display. This replaces the
  former polling cadence, which could leave a task hidden for nearly a minute.

## Continuous integration

- `.github/workflows/tests.yml` runs the unittest suite with Qt's offscreen
  platform on `macos-26` and `ubuntu-latest` for every pull request and every
  push to `main`. Its Linux job installs the few system libraries PySide6's
  wheels link against; add to that list if a new Qt module fails to import
  there.
- The workflow uses Python 3.14. PySide6 6.11 supports 3.10 to 3.14, so widen
  the matrix if an older interpreter has to keep working.

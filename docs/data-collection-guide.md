# Data collection: what every run records

Agreed 2026-11-27. Each run leaves one folder holding everything needed
to recover it later:
- what the robot did (actions, every motion, every output);
- what the camera saw (photos, crops);
- what the checks said, and what the operator answered.

The same folder serves three uses: diagnosing a run, retraining a site's
vision adapter (scene-check-guide §14-15), and building a dataset of
real robot work.

Status per part is in section 9. Only `robot.jsonl` is built so far; the
rest is the agreed design.

## 1. Rules

1. **Never slow the run.**
   - The workflow thread does no file work for this.
   - Photos come from frames the vision server already holds, so a
     capture never waits for the camera.
2. **One writer per file.** Each file has exactly one owner (section 3).
   Two owners never write the same fact.
3. **One format.** Every record is one JSON line with the same few
   platform keys (section 4). There are no special cases per project or
   per check.
4. **No project words in platform keys.** The platform writes its own
   words only (`action`, `photo`, `check`, `place`). Everything about the
   project goes in `args`, copied as the action declares it. Moving caps
   instead of vials changes no key.
5. **Nothing silent.** A photo that could not be saved, a file that could
   not be written, or a check that disagrees is a line in the console.
6. **Long and uniform over short and handwritten.** A 48-place survey is
   48 check lines, not a summary line.
7. **Images stay raw.** Nothing is ever drawn on a stored photo or crop.
   - Boxes, place names, answers and confidences are metadata in
     `episode.jsonl`.
   - A picture with labels on it (the label sheet, the rack view with
     green and red dots) is drawn when someone looks, from the image and
     its metadata, and is not stored.
   - Training needs clean pixels: a drawn box is a feature a model would
     learn. A corrected label is a metadata fix, not a new image.

## 2. The run folder

The folder is `<project>/log/<run stamp>/`, named like the run's records
folder (`Runtime.run_stamp`). It exists today with `workspace.log` and
`steps.log` (project-guide §3, "One folder per run").

```
<project>/log/
├── workspace.log                    the whole process's console (exists)
└── 2026-11-27_14-03-12/             one folder per run (exists)
    ├── workspace.log                this run's console lines (exists)
    ├── steps.log                    this run's [STEP] lines (exists)
    ├── robot.jsonl                  every robot command and reply (BUILT 2026-11-27)
    ├── episode.jsonl                actions, photos, checks, pauses, answers
    ├── photos/                      full frames
    │   ├── 0007_before_action_top.jpg
    │   ├── 0007_after_action_top.jpg
    │   ├── survey_14-03-12.512_top.jpg
    │   ├── every_minute_14-06-00.000_top.jpg
    │   └── foreign_object_14-06-23.512_top.jpg
    └── crops/                       full-resolution crops of the places
        ├── 0007_before_action_top_C2.png
        └── 0007_after_action_top_C2.png
```

- **Images are files, not folders.** Each image has exactly one `photo`
  line in `episode.jsonl` pointing to it (crops are named in their
  `check` line).
- **Everything else is metadata in `episode.jsonl`.** It is the run's
  index for all images.
- **On the Jetson unit both servers share one disk,** so the vision server
  writes the images straight into this folder. The workspace gives it the
  path in `run_started` (section 4).
- **Disk:** an SSD (NVMe), not a microSD card. Constant image writes wear
  an SD card; 128 GB holds about 2 months (section 8).

## 3. Who writes what

| File | Writer | How |
|---|---|---|
| `log/workspace.log`, `log/<run>/workspace.log` | orchestrator's log pump (`_RunLog`) | every console line, timestamped |
| `steps.log` | log pump | the `[STEP][` console lines |
| `episode.jsonl` | log pump | the `[episode] ` console lines, with the prefix and timestamp stripped |
| `robot.jsonl` | the workspace's `Core.robot_journal` | the same line it writes to `core/robot_log.jsonl`, while a run is open |
| `photos/`, `crops/` | vision server | image files only, no metadata |

**How a photo becomes a record:**
1. The workspace prints an `[episode]` line when an action starts or ends.
2. The same event goes to the vision server.
3. The vision server saves the image files and replies with their
   metadata and its check results.
4. The workspace prints each reply as an `[episode]` line.
5. The pump copies those lines into `episode.jsonl`, the same way it
   copies `[STEP]` lines into `steps.log`.

So `workspace.log` shows every action, photo and check in order, and
`episode.jsonl` is exactly those lines.

**If the vision server is down:** the actions still appear, and a missing
photo shows as an action with no `photo` line after it, plus a console
line saying the capture failed.

**Only under the orchestrator.** Like `steps.log`, run folders exist only
when the orchestrator launched the project. It passes the project's
`log/` folder as `WORKSPACE_LOG_DIR`; `Runtime.run_log_dir` is
`log/<stamp>` while a run is open. A notebook or bare script gets no run
folder.

## 4. `episode.jsonl`: the format

One JSON object per line.

**In the console** the line reads
`[2026-11-27 14:05:01] [episode] {...}`. **In the file** it is the
`{...}` only.

**Every line has three keys:**

| Key | Meaning |
|---|---|
| `t` | the exact time, in seconds, with milliseconds |
| `action_no` | which action of the run this belongs to: 1, 2, 3, … (0 before the first). Every run of an action gets a new number, retries included, so one number is one attempt. |
| `what` | what happened (the table below) |

**And the keys of that `what`:**

| `what` | Keys |
|---|---|
| `run_started` | `format` (1), `project`, `commit`, `scene_hash`, `run_dir`, `cameras` (name, camera fit, fit holes, fit error px), `models` (check models and adapters in use) |
| `action_started` | `action`, `args`, `joints`, `tool` |
| `action_ended` | `action`, `result` (`ok` / `failed` / `error`), `branch`, `facts` (`{"+": [...], "-": [...]}`), `joints`, `tool` |
| `photo` | `photo_kind`, `file`, `camera`, `size` (full sensor px), `scale` (downscale used), `exposure_us`, `iso`, `wb_k` |
| `check` | `check`, `place`, `answer`, `p` (confidence), `plan` (what the plan expects), `pass`, `photo` (the photo it used), `crop`, `box` (crop in full-res px) |
| `paused` / `resumed` | `reason` |
| `operator_answered` | `place`, `question`, `answer`, `crop` |
| `run_ended` | `result` (the run's end state), `flagged`, `flag_reasons` |

**What the main keys hold:**
- **`action`:** the BT leaf's name exactly as the engine already names it,
  e.g. `"cap(t3)"` (`bt/dsl.py`). The same string is in `workspace.log`
  and on the timeline, so one search finds all of them.
- **`args`:** the action's bound objects and params, copied as the action
  declares them. The platform never interprets them, and there is no
  `item` key, since not every action has an item.
- **`joints`:** the 8-value joint vector, the same vector the robot's own
  commands carry in `robot.jsonl`.
- **`format`:** says which version of this layout the run was written
  with. A reader of old and new runs checks it, and does not guess from
  which keys are present.

**Line order and `t`:** lines are printed in the order they arrive.
- A `before_action` photo may print just after its `action_started`
  although its `t` is a little earlier.
- Sort by `t` for the exact order.

**An example: action 7.**

The lines:
```json
{"t":1764252301.250,"action_no":7,"what":"action_started","action":"cap(t3)","args":{"place":"C2","torque":0.4},"joints":[12.1,40.3,-60.2,0.0,20.1,0.0,350.0,0.0],"tool":"capper"}
{"t":1764252301.180,"action_no":7,"what":"photo","photo_kind":"before_action","file":"photos/0007_before_action_top.jpg","camera":"top","size":[4056,3040],"scale":0.5,"exposure_us":30000,"iso":412,"wb_k":4870}
{"t":1764252301.310,"action_no":7,"what":"check","check":"place_state","place":"C2","answer":"open","p":0.98,"plan":"open","pass":true,"photo":"photos/0007_before_action_top.jpg","crop":"crops/0007_before_action_top_C2.png","box":[812,404,943,535]}
{"t":1764252318.400,"action_no":7,"what":"action_ended","action":"cap(t3)","result":"ok","branch":"capped","facts":{"+":["capped(t3)"],"-":["uncapped(t3)"]},"joints":[12.1,40.3,-60.2,0.0,20.1,0.0,350.0,0.0],"tool":"capper"}
{"t":1764252318.900,"action_no":7,"what":"photo","photo_kind":"after_action","file":"photos/0007_after_action_top.jpg","camera":"top","size":[4056,3040],"scale":0.5,"exposure_us":30000,"iso":418,"wb_k":4860}
{"t":1764252319.020,"action_no":7,"what":"check","check":"place_change","place":"C2","answer":"changed","plan":"changed","pass":true,"photo":"photos/0007_after_action_top.jpg","crop":"crops/0007_after_action_top_C2.png","box":[812,404,943,535]}
```

In plain words:
1. Action 7 is `cap(t3)` at C2.
2. Photo before. C2 holds an open vial, as the plan says.
3. Capping finished ok.
4. Photo after. C2 changed, as the plan says.

**`[episode]` lines replace the old leaf lines.** Today the console says
`BT leaf START: cap(t3)` and `BT leaf DONE : cap(t3) (branch=capped)`.
Those two lines become the `action_started` / `action_ended` episode
lines, so one moment is one line, not two.

## 5. Photos

**Which photos (`photo_kind`):**

| Kind | When |
|---|---|
| `before_action` | every action, the frame just before `action_started` |
| `after_action` | every action, the first frame 0.5 s after `action_ended` (v1; "after the robot is clear of the view" needs the visibility work) |
| `survey` | run start, and after every pause or resume: every place is checked |
| `every_minute` | once a minute while a run is open |
| `foreign_object` | the foreign-object check found something |

**Every action, not only actions that touch a place:** which actions
touch what is not known yet, so nothing is skipped.

**Outside a run nothing is saved.** There is no run folder then, and an
idle bench is mostly people.

**What the vision server does:**
- **It holds the frames.** It keeps a short ring buffer of frames, so
  `before_action` is already in memory when the event arrives.
- **Photo files:** the full frame downscaled to about 3 MP, JPEG
  quality 90, about 0.7 MB. Name:
  `<action_no 4 digits>_<photo_kind>_<camera>.jpg`, or, for kinds not
  tied to an action, `<photo_kind>_<HH-MM-SS.mmm>_<camera>.jpg`.
- **Crop files:** full-resolution PNG crops of the places the check
  read, `<photo name>_<place>.png`, since the downscaled photo loses
  the detail. Each crop's `box` in the full-resolution frame is in its
  `check` line.
- **`action_no` on time-based photos:** `every_minute` and
  `foreign_object` photos carry the `action_no` of the action running at
  that moment.
- **Camera settings** are what auto exposure and auto white balance
  actually chose for that frame. They are not set by hand
  (scene-check-guide §2.1).

## 6. Checks

The checks get plain names everywhere: in this file, in the vision
server and in the docs.

| Name | Was | Question |
|---|---|---|
| `place_state` | check A | What is in this place? (scene-check-guide §14) |
| `place_change` | before/after | Did the action change this place the way the plan says? |
| `foreign_object` | check B | Is there anything on the bench that should not be there? (scene-check-guide §4) |

**`place_state` runs on:**
- the `before_action` and `after_action` photos, for the places the
  action touched;
- every place on a `survey` photo.

**`foreign_object` runs on every frame.** Only frames where it finds
something are saved, plus the `every_minute` photo.

**What happens on a result** is scene-check-guide §15.2:
- a disagreement pauses the run;
- an unsure answer becomes an operator question;
- the answer is an `operator_answered` line.

## 7. `robot.jsonl`: every robot command (built)

While a run is open, every line `Core.robot_journal` writes to the
station's `core/robot_log.jsonl` also goes to `log/<run>/robot.jsonl`.
That covers every motion and every output write, which is how the
gripper and tools are driven, each with the robot's reply:
```json
{"ts":1793062363.08,"cid":106,"cmd":"smove","vid":15,"tag":"Recipe.park","a":[[[0.0,90.0,0.0,0.0,0.0,0.0,100.0,0.0]]],"k":{"vel":192.0,"accel":512.0,"jerk":1536.0}}
{"ts":1793062364.805,"cid":106,"cmd":"smove","ev":"ret","ms":1725,"ret":2}
```

**Why both files:**
- **`core/robot_log.jsonl`** is the station's rolling journal, written
  run or not (jogging, calibration). It rotates at 2 MB, so on a long run
  its start is lost.
- **`robot.jsonl`** is never rotated. It is the run's complete record,
  from `[run] start` to `[run] end`.

**How it is written** (`Core._robot_run_write`):
- one file per run, opened once and line-buffered, so every line is on
  disk when written;
- shared by every `Core`;
- a folder that cannot be written is one console line, and is not
  retried for that run.

**Recovering the robot at any moment** (e.g. a photo's `t`):
1. Find the motion command running at that time: the last command row
   before `t` whose reply comes after it.
2. Take its target joints, or the previous target if it had already
   finished.
3. The last output rows before `t` give the gripper and tool state.

Joints are exact whenever the robot was still. During a motion,
`robot.jsonl` gives the motion's start and target, not the sampled
position.

## 8. Retention and upload

### Retention on site

The rule applies to whole run folders: logs, photos and the robot record
together.

1. **Flagged runs:** a run is flagged if it had any pause, any failed
   action (`failed` or `error`), any `foreign_object` find, or any
   operator answer. The workspace writes `flagged` and `flag_reasons`
   into `run_ended`, so the rule never guesses.
2. **By age, from the run's stamp:**
   - unflagged runs are deleted after 30 days;
   - flagged runs are deleted after 365 days.
3. **Disk cap:** if the disk is still above 80 % after that, delete the
   oldest unflagged runs first. If that is not enough, delete the oldest
   flagged runs too, with a warning in `workspace.log` naming each deleted
   run.
4. **The open run is never deleted.**
5. **When:** at each run start, by the orchestrator's prune, the one owner
   of deleting run folders. The vision server only writes.

The three numbers are explicit in `launch.yaml`, not defaults:
```yaml
log_keep: {days: 30, flagged_days: 365, disk_max_percent: 80}
```

This replaces today's `RUN_LOGS_KEEP = 100` ("keep the newest 100 runs").
A run count says nothing about disk use, a 2-minute test and an 8-hour
batch count the same, and it deletes the flagged runs, which are the
valuable ones.

Deleting a run on site never touches its cloud copy.

### Upload

| Setting | Sends |
|---|---|
| `off` (the default) | nothing: "nothing leaves the site" |
| `selected` | flagged runs + a 10 % random sample of actions |
| `all` | every run folder |

**How:**
- set per site, explicitly;
- the upload runs nightly with `rclone`, from the unit that holds the
  folders;
- encrypted on our side before it leaves;
- with a bandwidth limit.

**Storage: Backblaze B2** (US company):
- **Regions:** US West, US East, EU Central (Amsterdam), Canada East
  (Toronto). A European customer's data goes to the EU region.
- **Price (2026 comparisons):** about $7 per TB per month. Downloads are
  free up to 3x what is stored each month.
- **Against Amazon S3 Standard:** about $23/TB per month and about
  $90/TB to download.
- **Training on cloud GPUs:** copy the needed runs to that cloud for the
  job (B2 to S3 is one `rclone` command, free to move), then delete them
  there. The master copy stays on B2.
- Check current prices on the providers' pages before signing.

**Privacy:**
- Full frames can show people and screens. Blurring people on site
  before upload comes later, not in v1 (decided 2026-11-27).
- Upload needs the customer's consent in their terms.
- Regulated customers can stay on `off`; everything works without
  upload.

### Size

These are estimates, not measured. Assumed: about 1,000 actions a day,
about 1.5 MB per action, a photo a minute, 250 days a year.

| Sent | Per day | Per year per bench | B2, year 1 / year 2 |
|---|---|---|---|
| `all` | about 1.8 GB | about 0.5 TB | about $20 / $60 |
| `selected` | about 0.2 GB | about 50 GB | about $2 / $6 |
| `all`, 24/7 bench | about 6 GB | about 1.5-2 TB | about $75 / $220 |

The first site's runs replace these with real numbers.

## 9. Status and order of work

| Part | Status |
|---|---|
| `log/<run>/` folder, `workspace.log`, `steps.log` | exists |
| `robot.jsonl` per run | built 2026-11-27 |
| `[episode]` lines for actions and runs, replacing `BT leaf START/DONE`; pump copies `episode.jsonl` | to build (workspace) |
| ring buffer, photos, crops, replies with metadata | to build (vision server) |
| `place_state` / `place_change` / `foreign_object` in the vision server, pause and operator question | to build (scene-check-guide §15) |
| retention rule replacing `RUN_LOGS_KEEP` | to build (orchestrator) |
| upload job | to build |

**Open:**
- **Cameras:** only the top camera in v1, or every camera? The names
  carry the camera either way.
- **`after_action` timing:** 0.5 s after `action_ended` in v1; later,
  "after the robot is clear of the view".

# recovery — the project's own way back from a robot stop

A small capping protocol (rack → decapper → cap → rack) whose `Place`
step is recovered by the project itself: when the robot raises an alarm
or hits something there, the operator gets this project's own large
screen, and what happens next is an ordinary action class.

## What this teaches

| Pattern | Where |
|---|---|
| **An action that ends on a robot stop** | `Place.on_stop = "place_failed"`: a branch of its `eff()`. Nothing moves; the next step is the one whose `pre` asks for `place_failed`. |
| **The recovery is an action class** | `RecoverPlace`: `self.stop` says what happened, `stop.go_out()` leaves the station, its branches say what became of the tube (`retry` / `seated` / `removed`). |
| **The project's own screen for a question** | `rt.ask(title, text, choices, screen="stopped", info={...})` + `launch.yaml` `recover: hmi/recover.js`. |
| **Where the tube is decides the question** | `stop.holding`: still in the gripper → try again or take it out; already let go → go on or take it out. |

## The flow

```
Place(A1) stops
  └─ RecoverPlace(A1)
       screen "stopped"                     [Move out]
       the robot leaves the decapper
       screen "in_gripper"                  [Try again]  [Take the tube out]
         or "in_decapper" (it had let go)   [Go on]      [Take the tube out]
  └─ Place(A1) again · Cap(A1) · or on with A2
```

## The screen

`hmi/recover.js` draws the question; the platform owns the rest:

- the window opens with the question and closes when it is answered;
- its × only hides it: the run stays paused, and the Start tile, which
  reads **Answer**, or the message line brings it back;
- the bar stays uncovered: Park and Kill always work;
- without the file, or if it fails to load, the same question is a small
  card with the same answers.

## Copy it into your project

1. `hmi/recover.js`, and the `recover:` line in `launch.yaml`.
2. `on_stop` and its branch on your action; your recovery class after it
   in the `ROUTE`, with no `tool` (it takes over what the robot holds).
3. One entry in `SCREENS` per `screen=` name you ask with.

## Run it

```bash
cd examples/recovery
sudo python3 main.py
```

In simulation nothing gets hit, so the run goes through without the
recovery. `python3 -m workspace.tests.recover_screen 1` (from
`workspace/`) runs this project with a hit in `Place` and works the
screen in a browser.

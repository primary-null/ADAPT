# Saved flows

A flow is a short list of steps, such as opening an app, tapping a button and
waiting for a screen, saved in a `.flow.json` file. ADAPT can replay it on one
phone or on several. AI clients can run the same steps with the MCP tool
[`run_steps`](mcp-access.md#several-steps-in-one-call).

```text
adapt flow check examples/settings-search.flow.json
adapt flow run examples/settings-search.flow.json -s SERIAL --var QUERY=Battery
adapt flow run examples/settings-search.flow.json -s SERIAL --var QUERY=Battery --yes
adapt flow run FILE -s SERIAL_1 -s SERIAL_2 --yes --json
```

`adapt flow check` reads the file and reports mistakes without contacting a phone.
`adapt flow run` shows the steps it would run; add `--yes` to run them. You always
name each phone with `-s`. ADAPT never picks one for you.

## The file

```json
{
  "schema": "adapt.flow/1",
  "name": "Open the battery page",
  "package": "com.android.settings",
  "steps": [
    {
      "label": "Open Settings",
      "tool": "app_launch",
      "args": { "package": "com.android.settings" },
      "expect": { "text": "Battery", "match": "contains" }
    },
    {
      "label": "Open Battery",
      "tool": "ui_tap_text",
      "args": { "text": "Battery", "scroll_to": true }
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `schema` | Always `adapt.flow/1` |
| `name` | 1 to 120 characters |
| `description`, `package` | Optional; shown in reports |
| `variables` | Optional list of names the steps use as `${NAME}` |
| `steps` | 1 to 20 steps, run in order |

The file is UTF-8 JSON of at most 256 KB. Unknown or repeated fields are refused.

## Steps

Each step has a `tool` and its `args`, and may have a `label`, an `expect` and a `screenshot`.

| Tool | Arguments |
| --- | --- |
| `app_launch` | `package`, optional `activity`, `wait` |
| `app_stop`, `app_state` | `package` |
| `app_open_link` | `uri`, optional `package` |
| `ui_tap_text` | `text` or `resource_id`, optional `match`, `near`, `index`, `scroll_to`, `hold_ms`, `count`, `require`, `forbid` |
| `ui_wait` | `text` or `resource_id`, optional `match`, `near`, `gone`, `timeout_s` (1 to 55) |
| `tap` | `x`, `y`, optional `hold_ms`, `count` |
| `pinch` | `x`, `y`, `start_distance`, `end_distance` in pixels, optional `duration_ms` |
| `swipe` | `x1`, `y1`, `x2`, `y2`, optional `duration_ms`, `fingers` (1 or 2) |
| `key` | One `key` or an ordered `keys` array, optional `repeat`. For example, `["TAB", "CTRL+C"]` sends Tab, then Ctrl+C. |
| `type` | `text`, optional `char_delay_ms` |
| `pause` | `duration_ms` (1 to 10000). Prefer `ui_wait` or `expect` when there is something to wait for. |
| `log_mark` | none |

`match` is `exact` (the default), `ignore_case` or `contains`. `ui_tap_text` works
on phones with different screen sizes; `tap`, `swipe` and `pinch` use fixed coordinates.

`near` picks one of several elements with the same name by a label beside it:
`"text": "Edit", "near": "Work"` is the Edit button in the row that says Work.

`hold_ms` presses and holds for that many milliseconds (up to 15000), and `"count": 2` is a
double tap. Use one or the other.

`require` and `forbid` are lists of texts that must, or must not, be on the screen before the
tap. `"text": "Delete", "require": ["Test item"]` deletes only while Test item is showing;
otherwise the step fails and nothing is tapped.

`expect` waits after the step until an element shows, or with `"gone": true` until
it disappears. It takes `text` or `resource_id`, optional `match` and `near`, and `timeout_s`
from 1 to 30 (10 by default). If it is not met, the step fails.

`"screenshot": true` takes a picture after the step, once `expect` is met. A flow can have up to
four of these steps. `--pictures NEW_FOLDER` saves them, named after the step: `step02.png`, or
`phone1-step02.png` with several phones. The pictures show whatever is on the screen, also text
that a `type` step entered.

## Variables

List each name in `variables`, write `${NAME}` in a step, and give its value when
you run the flow:

- `--var NAME=VALUE` for ordinary values.
- `--var-stdin NAME` for one value read from standard input, which keeps it out of
  your shell history.

ADAPT never shows the text of a `type` step in previews, results or errors, only
its length. Other arguments are shown, so use a private value only in `type` steps.
Text that contains `${` is always read as a variable.

## Results

Every step is checked before the first one runs. Steps then run in order and stop
at the first failure. `--timeout` limits the whole flow on each phone, from 1 to
120 seconds (60 by default). With several phones, the flow runs on one phone after
another, and a failure on one does not stop the others.

Keep the phone unlocked and its screen on. If a step fails because it was not, ADAPT says so.

`--json` prints one report with each phone's `status` (`passed`, `failed`,
`timed_out`, `cancelled` or `invalid`), the steps that ran, how long each took and
the step that failed. The command exits with `0` only if every phone passed.

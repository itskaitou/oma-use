# Companion protocol, version 1

HTTP/1.1 with JSON on `127.0.0.1:8791`. Any app that speaks it works with `oma-use android --companion`.

Every request needs `Authorization: Bearer TOKEN`; without it the answer is 401. Answers are `{"ok": true, ...}`, or `{"ok": false, "error": "why"}` with another status than 200.

| Request | Answer |
|---|---|
| `GET /v1/health` | `{name, protocol: 1, displays: [0]}` |
| `GET /v1/screen?display=0` | `{display, width, height, seq, package, activity, keyboard, xml}` |
| `GET /v1/frame.jpg?display=0&w=720&q=70` | a JPEG at most `w` pixels wide |
| `GET /v1/apps` | `{apps: [{package, label}]}` |
| `POST /v1/act` | `{}` when it was done |

## The screen
`seq` numbers the reading. `keyboard` is the package of the keyboard in use. `xml` is what `uiautomator dump` writes, in windows:

```xml
<screen>
  <window type="application" bounds="[0,0][1080,2400]">
    <node node="0" text="" hint="Search" resource-id="com.example.notes:id/search" class="android.widget.EditText"
          package="com.example.notes" clickable="true" editable="true" bounds="[40,120][1040,220]"></node>
  </window>
  <window type="ime" bounds="[0,1500][1080,2400]"></window>
</screen>
```

- `type`: `application`, `system`, `ime`, `accessibility_overlay` or `other`. The last window lies on top. The keyboard and overlays come without nodes.
- `node` names the node in an action. Attributes that are false or empty may be left out; `enabled` and `visible-to-user` count as true then.
- The text of a node with `password="true"` is never sent.

## Actions
`{"action": A, "display": 0, "seq": 7, "node": "12", ...}`. With `node`, `seq` must be that of the latest reading of the display. x and y are pixels of the display.

| Action | Fields | |
|---|---|---|
| `tap`, `long_press` | `x`, `y`, `node`? | the node's own click, else a touch at x, y |
| `set_text` | `text`, `node` | replaces the field's text (`ACTION_SET_TEXT`), without focus or keyboard. 403 for a password field |
| `enter` | `node` | the keyboard's enter, search or go key |
| `scroll` | `direction`, `x`, `y`, `x2`, `y2`, `node`? | `down` shows what is further down. The node's own scroll, else a swipe from x, y to x2, y2 |
| `back` | | 501 on a display where it can't be done |
| `open_app` | `package` | its launcher activity, on that display |

| Status | Meaning |
|---|---|
| 400 | the request makes no sense |
| 401 | wrong token |
| 403, 500, 501 | refused, failed, or can't be done here. Nothing was done, except that Android can cut a touch short (500) |
| 404 | no such address or display |
| 409 | `stale`: the node changed, moved or is gone, or there is a newer reading. Nothing was done; read the screen again |
| 503 | no picture now |

A client must not repeat a `POST /v1/act` whose answer got lost: it may have been carried out.

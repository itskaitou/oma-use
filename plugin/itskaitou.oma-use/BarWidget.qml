import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
  id: root
  moduleName: "itskaitou.oma-use"

  visible: true

  // --- Inspectable & testable state (also driveable via `omarchy agent look plugin --set ...`) ---
  property bool voiceListening: false
  property string voiceHeard: ""
  property string voiceScreens: "Both screens"

  property bool liveActive: false
  property string liveScreen: "Left screen"
  property string liveStatus: ""

  property bool swarmActive: false
  property var swarmTasks: []

  property bool bgActive: false
  property int windowCount: 0
  property var sessionsList: []

  property bool safetyPaused: false
  property string safetyTitle: ""
  property string safetyDetail: ""
  property string safetySlotId: ""
  property string safetyGateId: ""

  property string selectedTaskId: ""
  property bool hoverOpen: false
  property bool pinnedOpen: false
  property bool pillHovered: false

  property string previewSource: ""
  property int previewSerial: 0
  property bool previewToggle: false
  property string pendingShotPath: ""
  property string actionError: ""
  property string lastAction: ""

  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property string stateHome: Quickshell.env("XDG_STATE_HOME") || (homeDir ? homeDir + "/.local/state" : "")
  readonly property string runtimeDir: Quickshell.env("XDG_RUNTIME_DIR") || "/tmp"
  readonly property string bgStatusFilePath: stateHome ? stateHome + "/oma-use/bg/status.json" : ""
  readonly property string barStatusFilePath: stateHome ? stateHome + "/oma-use/bar-status.json" : ""
  readonly property string omaUseBin: homeDir ? homeDir + "/.local/bin/oma-use" : "oma-use"

  readonly property bool verticalBar: bar ? bar.vertical : false
  readonly property int barSize: bar ? bar.barSize : Style.bar.sizeHorizontal
  readonly property color barInk: bar ? bar.barForeground : Commons.Color.bar.text
  readonly property color warnColor: Commons.Color.warning
  readonly property color accentColor: Commons.Color.accent

  // Unified background tasks: hidden `oma-use bg` sessions + off-screen workspace 8 swarm slots
  readonly property var unifiedBgTasks: {
    var out = []
    var bgList = root.sessionsList || []
    for (var i = 0; i < bgList.length; i++) {
      var s = bgList[i]
      if (!s || !s.session) continue
      // An empty warm hidden display (0 open windows) is idle, not active background work
      if ((Number(s.windows) || 0) <= 0) continue
      // Skip factory-slot-* sessions here when they are already represented in swarmTasks
      if (/^factory-slot-\d+$/.test(String(s.session)) && root.swarmActive) continue
      var title = (s.titles && s.titles.length > 0) ? String(s.titles[0]) : (s.session === "default" ? strings.t("hiddenDisplay") : String(s.session))
      out.push({
        id: "bg:" + String(s.session),
        kind: "bg",
        session: String(s.session),
        title: title,
        where: strings.t("hiddenDisplay"),
        windows: Number(s.windows) || 0,
        titles: s.titles || []
      })
    }
    var swList = root.swarmTasks || []
    for (var j = 0; j < swList.length; j++) {
      var t = swList[j]
      if (!t) continue
      out.push({
        id: "swarm:" + String(t.id || j),
        kind: "swarm",
        slotId: String(t.id || ""),
        session: String(t.session || ""),
        title: root.sanitizePlain(t.title || t.id || "Task", 48),
        where: root.sanitizePlain(t.where || strings.t("workspace8"), 24),
        windows: 1,
        titles: []
      })
    }
    return out
  }

  readonly property bool hasBgWork: root.unifiedBgTasks.length > 0

  // Strict single-state priority: needs_you > listening > working_live > working_bg > idle
  readonly property string effectiveState: {
    if (root.safetyPaused) return "needs_you"
    if (root.voiceListening) return "listening"
    if (root.liveActive) return "working_live"
    if (root.hasBgWork) return "working_bg"
    return "idle"
  }

  readonly property bool isIdle: root.effectiveState === "idle"
  readonly property bool isListening: root.effectiveState === "listening"
  readonly property bool isWorkingLive: root.effectiveState === "working_live"
  readonly property bool isWorkingBg: root.effectiveState === "working_bg"
  readonly property bool isNeedsYou: root.effectiveState === "needs_you"
  readonly property bool isWorking: root.isWorkingLive || root.isWorkingBg
  readonly property bool popupOpen: !root.isIdle && (root.hoverOpen || root.pinnedOpen)

  readonly property var currentBgTask: {
    var list = root.unifiedBgTasks || []
    if (list.length === 0) return null
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === root.selectedTaskId) return list[i]
    }
    return list[0]
  }

  // Natural pill sizing (grows leftward in centerBegin -> 0 px clock drift)
  readonly property real pillHeight: Math.min(Style.space(20), Math.max(Style.space(18), root.barSize - Style.space(6)))
  readonly property real targetPillWidth: {
    if (root.verticalBar) return root.barSize
    if (root.isIdle) return Style.space(30)
    if (root.isListening) return Math.max(Style.space(66), listenRow.implicitWidth + Style.space(14))
    if (root.isNeedsYou) return Math.max(Style.space(94), needsRow.implicitWidth + Style.space(18))
    // Working (live or bg)
    return Math.max(Style.space(36), workRow.implicitWidth + Style.space(14))
  }

  implicitWidth: root.verticalBar ? root.barSize : (pill.width + Style.space(4))
  implicitHeight: root.verticalBar ? Style.bar.iconSlot : root.barSize

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  function close() {
    root.hoverOpen = false
    root.pinnedOpen = false
  }

  function sanitizePlain(val, maxLen) {
    var s = String(val === undefined || val === null ? "" : val)
    s = s.replace(/[\r\n\t]+/g, " ").replace(/[<>]/g, "").trim()
    return s.length > maxLen ? s.slice(0, maxLen - 1) + "…" : s
  }

  function validSessionName(s) {
    return /^[a-zA-Z0-9._-]{1,48}$/.test(String(s || ""))
  }

  function applyBgStatusText(raw) {
    if (!raw || raw.length > 65536) {
      root.bgActive = false
      root.windowCount = 0
      root.sessionsList = []
      return
    }
    try {
      var data = JSON.parse(raw)
      var rawSessions = Array.isArray(data.sessions) ? data.sessions.slice(0, 8) : []
      var cleanSessions = []
      var total = 0
      for (var i = 0; i < rawSessions.length; i++) {
        var s = rawSessions[i]
        if (!s || !validSessionName(s.session)) continue
        var wc = Math.max(0, Math.min(200, Number(s.windows) || 0))
        var rawTitles = Array.isArray(s.titles) ? s.titles.slice(0, 4) : []
        var titles = []
        for (var j = 0; j < rawTitles.length; j++) {
          var t = sanitizePlain(rawTitles[j], 56)
          if (t.length > 0) titles.push(t)
        }
        total += wc
        cleanSessions.push({
          session: String(s.session),
          width: Math.max(0, Math.min(8192, Number(s.width) || 1920)),
          height: Math.max(0, Math.min(8192, Number(s.height) || 1080)),
          windows: wc,
          titles: titles
        })
      }
      root.sessionsList = cleanSessions
      root.bgActive = Boolean(data.active) && cleanSessions.length > 0
      root.windowCount = total
      if (!root.hasBgWork && root.isIdle) {
        root.close()
        root.previewSource = ""
      }
    } catch (e) {
      root.bgActive = false
      root.windowCount = 0
      root.sessionsList = []
    }
  }

  function applyBarStatusText(raw) {
    if (!raw || raw.length > 65536) {
      root.voiceListening = false
      root.voiceHeard = ""
      root.liveActive = false
      root.liveStatus = ""
      root.swarmActive = false
      root.swarmTasks = []
      root.safetyPaused = false
      root.safetyTitle = ""
      root.safetyDetail = ""
      root.safetyGateId = ""
      return
    }
    try {
      var data = JSON.parse(raw)
      var v = data.voice || {}
      root.voiceListening = Boolean(v.listening)
      root.voiceHeard = sanitizePlain(v.heard || "", 72)
      root.voiceScreens = sanitizePlain(v.screens || strings.t("bothScreens"), 28)

      var l = data.live || {}
      root.liveActive = Boolean(l.active)
      root.liveScreen = sanitizePlain(l.screen || "Left screen", 24)
      root.liveStatus = sanitizePlain(l.status || l.goal || "", 88)

      var sw = data.swarm || {}
      var rawTasks = Array.isArray(sw.tasks) ? sw.tasks.slice(0, 8) : []
      var cleanTasks = []
      for (var i = 0; i < rawTasks.length; i++) {
        var tk = rawTasks[i]
        if (!tk) continue
        cleanTasks.push({
          id: sanitizePlain(tk.id || ("slot-" + (i + 1)), 24),
          session: validSessionName(tk.session) ? String(tk.session) : "",
          title: sanitizePlain(tk.title || tk.id || "Task", 48),
          where: sanitizePlain(tk.where || strings.t("workspace8"), 24),
          state: sanitizePlain(tk.state || "running", 16)
        })
      }
      root.swarmTasks = cleanTasks
      root.swarmActive = Boolean(sw.active) && cleanTasks.length > 0

      var sf = data.safety || {}
      root.safetyPaused = Boolean(sf.paused)
      root.safetyTitle = sanitizePlain(sf.title || "", 60)
      root.safetyDetail = sanitizePlain(sf.detail || "", 120)
      root.safetySlotId = sanitizePlain(sf.slotId || "", 24)
      root.safetyGateId = /^[0-9a-f]{16}$/.test(String(sf.gateId || "")) ? String(sf.gateId) : ""

      if (root.isIdle) {
        root.close()
        root.actionError = ""
      }
    } catch (e) {
      // Keep last valid state on transient parse error
    }
  }

  // Zero-polling WatchedFile watchers (handles atomic os.replace cleanly, 0 timers when idle)
  Commons.WatchedFile {
    id: bgStatusWatcher
    path: root.bgStatusFilePath
    onTextChanged: root.applyBgStatusText(text)
  }

  Commons.WatchedFile {
    id: barStatusWatcher
    path: root.barStatusFilePath
    onTextChanged: root.applyBarStatusText(text)
  }

  Component.onCompleted: {
    root.applyBgStatusText(bgStatusWatcher.text)
    root.applyBarStatusText(barStatusWatcher.text)
  }

  // Hover-intent open & grace close (ONLY active when state != idle)
  readonly property bool pointerOver: root.pillHovered || popup.containsMouse

  onPointerOverChanged: {
    if (root.isIdle || root.pinnedOpen) return
    if (pointerOver) {
      hoverCloseTimer.stop()
      if (!root.hoverOpen) hoverOpenTimer.restart()
    } else {
      hoverOpenTimer.stop()
      if (root.hoverOpen) hoverCloseTimer.restart()
    }
  }

  onPopupOpenChanged: {
    if (root.popupOpen && root.bar) root.bar.hideTooltip(pill)
  }

  Timer {
    id: hoverOpenTimer
    interval: 110
    repeat: false
    onTriggered: {
      if (!root.isIdle && root.pointerOver) root.hoverOpen = true
    }
  }

  Timer {
    id: hoverCloseTimer
    interval: 240
    repeat: false
    onTriggered: {
      if (!root.pointerOver && !root.pinnedOpen) root.hoverOpen = false
    }
  }

  // Subtle waveform phase ticker: runs ONLY while actively listening
  property int waveTick: 0
  Timer {
    id: waveTimer
    interval: 130
    repeat: true
    running: root.isListening && root.visible
    onTriggered: root.waveTick = (root.waveTick + 1) % 24
  }

  // Live 16:10 preview refresher: runs ONLY while glance panel is open on a background task
  function capturePreview() {
    if (!root.popupOpen || !root.isWorkingBg || shotProc.running) return
    var task = root.currentBgTask
    if (!task || !validSessionName(task.session)) return
    root.previewToggle = !root.previewToggle
    var outPath = root.runtimeDir + "/oma-use-bar-preview-" + (root.previewToggle ? "a" : "b") + ".png"
    root.pendingShotPath = outPath
    shotProc.command = [root.omaUseBin, "bg", "--session", task.session, "shot", "--scale", "540", "--out", outPath]
    shotProc.running = true
  }

  Timer {
    id: previewTimer
    interval: 550
    repeat: true
    running: root.popupOpen && root.isWorkingBg
    triggeredOnStart: true
    onTriggered: root.capturePreview()
  }

  Process {
    id: shotProc
    onExited: function(exitCode) {
      if (exitCode === 0 && root.pendingShotPath.length > 0) {
        root.previewSerial += 1
        root.previewSource = "file://" + root.pendingShotPath + "?v=" + root.previewSerial
      }
    }
  }

  Process {
    id: actionProc
    stderr: StdioCollector { id: actionErr; waitForEnd: true }
    onExited: function(exitCode) {
      barStatusWatcher.reread()
      bgStatusWatcher.reread()
      if (exitCode === 0) {
        root.actionError = ""
        return
      }
      var raw = String(actionErr.text || "").trim()
      var lines = raw ? raw.split("\n") : []
      var detail = ""
      for (var i = lines.length - 1; i >= 0; i--) {
        var line = lines[i].trim()
        if (line.length > 0) { detail = line; break }
      }
      root.actionError = root.sanitizePlain(detail || ((root.lastAction || "action") + " failed"), 88)
    }
  }

  function runCmd(label, argv, closeAfter) {
    if (actionProc.running) return
    root.actionError = ""
    root.lastAction = label
    actionProc.command = argv
    if (closeAfter) root.close()
    actionProc.running = true
  }

  function toggleVoice() {
    if (root.isListening) {
      root.runCmd("voice-stop", [root.omaUseBin, "voice", "stop", "--voice-only"], true)
    } else {
      root.runCmd("voice-toggle", [root.omaUseBin, "voice", "toggle"], false)
    }
  }

  function stopAllWork() {
    root.runCmd("stop", [root.omaUseBin, "voice", "stop"], true)
  }

  // A paused live run carries a gate id and waits for this answer; without one the card is only a notice
  function answerSafety(approve) {
    if (root.safetyGateId === "") {
      if (approve) root.runCmd("continue", [root.omaUseBin, "voice", "clear-safety"], true)
      else root.stopAllWork()
      return
    }
    root.runCmd(approve ? "approve" : "deny", [root.omaUseBin, "voice", approve ? "approve" : "deny", "--gate", root.safetyGateId], true)
  }

  function runBgTaskAction(subcmd) {
    var task = root.currentBgTask
    if (!task) return
    if (task.kind === "swarm") {
      if (subcmd === "primary") {
        root.runCmd("jump", [root.omaUseBin, "ws", "focus", "18"], true)
      } else if (subcmd === "stop") {
        var sid = task.slotId || "--all"
        root.runCmd("stop", [root.omaUseBin, "swarm", "stop", sid], true)
      }
      return
    }
    if (!validSessionName(task.session)) return
    if (subcmd === "primary") {
      root.runCmd("peek", [root.omaUseBin, "bg", "--session", task.session, "peek", "start", "--size", "520x380"], true)
    } else if (subcmd === "clean") {
      root.runCmd("clean", [root.omaUseBin, "bg", "--session", task.session, "clean"], false)
    } else if (subcmd === "stop") {
      root.runCmd("stop", [root.omaUseBin, "bg", "--session", task.session, "stop"], true)
    }
  }

  readonly property string currentTooltip: {
    if (root.popupOpen) return ""
    if (root.actionError !== "") return root.actionError
    if (root.isListening) return strings.t("tooltipListening")
    if (root.isNeedsYou) return strings.t("tooltipNeedsYou")
    if (root.isWorking) return strings.t("tooltipWorking")
    return strings.t("tooltipIdle")
  }

  // ==================== CENTER BAR PILL (LEFT OF CLOCK) ====================
  Rectangle {
    id: pill
    anchors.verticalCenter: parent.verticalCenter
    anchors.horizontalCenter: parent.horizontalCenter
    width: root.targetPillWidth
    height: root.pillHeight
    radius: Style.space(6)
    clip: true

    Behavior on width {
      NumberAnimation { duration: Style.duration(200); easing.type: Easing.OutCubic }
    }

    color: {
      if (root.isNeedsYou) return Qt.alpha(root.warnColor, 0.16)
      if (root.isListening) return Qt.alpha(root.accentColor, 0.16)
      if (root.isWorking) return Qt.alpha(root.accentColor, 0.10)
      if (root.pillHovered) return Qt.alpha(root.accentColor, 0.12)
      return "transparent"
    }

    border.width: 1
    border.color: {
      if (root.isNeedsYou) return Qt.alpha(root.warnColor, 0.72)
      if (root.popupOpen || root.pillHovered) return Qt.alpha(root.accentColor, 0.72)
      return "transparent"
    }

    Behavior on color { ColorAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic } }
    Behavior on border.color { ColorAnimation { duration: Style.duration(140); easing.type: Easing.OutCubic } }

    // 1. IDLE: bare, mathematically centered bar-foreground mark (matches clock & right icons)
    OpticalGlyph {
      visible: root.isIdle
      anchors.centerIn: parent
      width: Style.bar.iconCanvas
      height: Style.bar.iconCanvas
      text: "󱄄"
      fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
      fontSize: Style.font.body
      paintedSize: Style.bar.iconSize
      color: root.pillHovered ? root.accentColor : root.barInk
    }

    // 2. LISTENING: green mark + crisp animated level bars
    Row {
      id: listenRow
      visible: root.isListening
      anchors.centerIn: parent
      spacing: Style.space(5)

      OpticalGlyph {
        anchors.verticalCenter: parent.verticalCenter
        width: Style.bar.iconCanvas
        height: Style.bar.iconCanvas
        text: "󱄄"
        fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
        fontSize: Style.font.body
        paintedSize: Style.bar.iconSize
        color: root.accentColor
      }

      Row {
        anchors.verticalCenter: parent.verticalCenter
        spacing: 1
        Repeater {
          model: [0.35, 0.85, 0.55, 0.95, 0.45, 0.78, 0.40, 0.88, 0.50, 0.72]
          delegate: Rectangle {
            required property real modelData
            required property int index
            anchors.verticalCenter: parent.verticalCenter
            width: 2
            radius: 1
            color: root.accentColor
            readonly property real phase: Math.abs(Math.sin((root.waveTick * 0.55) + index * 0.75))
            height: Math.max(3, Math.round(Style.space(11) * (0.28 + 0.72 * ((modelData + phase) * 0.5))))
            Behavior on height { NumberAnimation { duration: Style.duration(110); easing.type: Easing.OutCubic } }
          }
        }
      }
    }

    // 3. WORKING (Live or Background): green mark + breathing dot (+ count only for 2+ bg tasks)
    Row {
      id: workRow
      visible: root.isWorking
      anchors.centerIn: parent
      spacing: Style.space(5)

      OpticalGlyph {
        anchors.verticalCenter: parent.verticalCenter
        width: Style.bar.iconCanvas
        height: Style.bar.iconCanvas
        text: "󱄄"
        fontFamily: root.bar ? root.bar.fontFamily : Style.font.family
        fontSize: Style.font.body
        paintedSize: Style.bar.iconSize
        color: root.accentColor
      }

      Rectangle {
        id: workDot
        anchors.verticalCenter: parent.verticalCenter
        width: Style.space(5)
        height: Style.space(5)
        radius: Style.space(3)
        color: root.accentColor

        SequentialAnimation on opacity {
          running: root.isWorking && root.visible
          loops: Animation.Infinite
          NumberAnimation { to: 0.32; duration: Style.duration(900); easing.type: Easing.InOutSine }
          NumberAnimation { to: 1.0; duration: Style.duration(900); easing.type: Easing.InOutSine }
        }
      }

      Text {
        visible: root.isWorkingBg && root.unifiedBgTasks.length > 1
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        text: Commons.I18n.formatNumber(root.unifiedBgTasks.length)
        color: Commons.Color.muted
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: Style.font.caption
      }
    }

    // 4. NEEDS YOU (Safety Gate): amber dot + "Needs you"
    Row {
      id: needsRow
      visible: root.isNeedsYou
      anchors.centerIn: parent
      spacing: Style.space(6)

      Rectangle {
        anchors.verticalCenter: parent.verticalCenter
        width: Style.space(5)
        height: Style.space(5)
        radius: Style.space(3)
        color: root.warnColor
      }

      Text {
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        text: strings.t("needsYou")
        color: root.barInk
        font.family: root.bar ? root.bar.fontFamily : Style.font.family
        font.pixelSize: Style.font.body
      }
    }

    MouseArea {
      id: pillMouse
      anchors.fill: parent
      acceptedButtons: Qt.LeftButton | Qt.RightButton
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onEntered: {
        root.pillHovered = true
        if (root.bar && root.currentTooltip !== "") {
          root.bar.showTooltip(pill, root.currentTooltip)
        }
      }
      onExited: {
        root.pillHovered = false
        if (root.bar) root.bar.hideTooltip(pill)
      }
      onClicked: function(mouse) {
        if (root.bar) root.bar.hideTooltip(pill)
        if (mouse.button === Qt.RightButton) {
          if (root.isWorkingBg) root.runBgTaskAction("primary")
          else if (!root.isIdle) root.pinnedOpen = !root.pinnedOpen
          return
        }
        if (root.isIdle || root.isListening) {
          root.toggleVoice()
        } else {
          root.pinnedOpen = !root.pinnedOpen
          if (!root.pinnedOpen) root.hoverOpen = false
        }
      }
    }
  }

  // ==================== DEAD-CENTERED HOVER GLANCE PANEL ====================
  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    centerOnBar: true
    open: root.popupOpen
    triggerMode: root.pinnedOpen ? "click" : "hover"
    borderColor: root.isNeedsYou ? root.warnColor : Commons.Color.popups.border
    contentWidth: popup.fittedContentWidth(
      root.isWorkingBg ? Style.space(380)
      : (root.isListening ? Style.space(350) : Style.space(360))
    )
    contentHeight: popup.fittedContentHeight(cardCol.implicitHeight)

    Column {
      id: cardCol
      width: parent.width
      spacing: Style.space(9)

      // ---------- STATE A: LISTENING ----------
      Row {
        visible: root.isListening
        width: parent.width
        spacing: Style.space(10)

        Row {
          anchors.verticalCenter: parent.verticalCenter
          spacing: 2
          Repeater {
            model: [0.4, 0.9, 0.55, 1.0, 0.5, 0.85, 0.45]
            delegate: Rectangle {
              required property real modelData
              required property int index
              anchors.verticalCenter: parent.verticalCenter
              width: 2
              radius: 1
              color: root.accentColor
              readonly property real phase: Math.abs(Math.sin((root.waveTick * 0.55) + index * 0.85))
              height: Math.max(4, Math.round(Style.space(14) * (0.28 + 0.72 * ((modelData + phase) * 0.5))))
              Behavior on height { NumberAnimation { duration: Style.duration(110); easing.type: Easing.OutCubic } }
            }
          }
        }

        Column {
          anchors.verticalCenter: parent.verticalCenter
          width: Math.max(Style.space(120), parent.width - Style.space(98))
          spacing: Style.space(2)

          Text {
            width: parent.width
            textFormat: Text.PlainText
            elide: Text.ElideLeft
            text: root.voiceHeard !== "" ? root.voiceHeard : strings.t("listeningPlaceholder")
            color: Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.body
          }

          Text {
            width: parent.width
            textFormat: Text.PlainText
            elide: Text.ElideRight
            text: strings.t("listeningSub").arg(root.voiceScreens)
            color: Commons.Color.popups.text
            opacity: 0.68
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
          }
        }

        Rectangle {
          anchors.verticalCenter: parent.verticalCenter
          width: stopListenTxt.implicitWidth + Style.space(16)
          height: Style.space(26)
          radius: Style.space(6)
          color: stopListenArea.containsMouse ? Qt.alpha(Commons.Color.urgent, 0.16) : Qt.alpha(Commons.Color.popups.text, 0.06)
          border.color: stopListenArea.containsMouse ? Commons.Color.urgent : Qt.alpha(Commons.Color.popups.text, 0.20)
          border.width: 1

          Behavior on color { ColorAnimation { duration: Style.duration(120) } }

          Text {
            id: stopListenTxt
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: "󰓛 " + strings.t("stop")
            color: stopListenArea.containsMouse ? Commons.Color.urgent : Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
          }

          MouseArea {
            id: stopListenArea
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.toggleVoice()
          }
        }
      }

      // ---------- STATE B: WORKING LIVE (ON-SCREEN) ----------
      Column {
        visible: root.isWorkingLive
        width: parent.width
        spacing: Style.space(8)

        Row {
          width: parent.width
          spacing: Style.space(8)

          Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(6)
            height: Style.space(6)
            radius: Style.space(3)
            color: root.accentColor
          }

          Text {
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(Style.space(80), parent.width - liveBtns.implicitWidth - Style.space(22))
            textFormat: Text.PlainText
            elide: Text.ElideRight
            text: strings.t("activeHeader").arg(root.liveScreen)
            color: Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            font.bold: true
          }

          Row {
            id: liveBtns
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(6)

            Rectangle {
              width: voiceBtnTxt.implicitWidth + Style.space(14)
              height: Style.space(26)
              radius: Style.space(6)
              color: voiceBtnArea.containsMouse ? Qt.alpha(root.accentColor, 0.18) : Qt.alpha(Commons.Color.popups.text, 0.06)
              border.color: voiceBtnArea.containsMouse ? root.accentColor : Qt.alpha(Commons.Color.popups.text, 0.20)
              border.width: 1
              Behavior on color { ColorAnimation { duration: Style.duration(120) } }

              Text {
                id: voiceBtnTxt
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: "󰍬 " + strings.t("voice")
                color: Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }

              MouseArea {
                id: voiceBtnArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.toggleVoice()
              }
            }

            Rectangle {
              width: stopLiveTxt.implicitWidth + Style.space(14)
              height: Style.space(26)
              radius: Style.space(6)
              color: stopLiveArea.containsMouse ? Qt.alpha(Commons.Color.urgent, 0.16) : Qt.alpha(Commons.Color.popups.text, 0.06)
              border.color: stopLiveArea.containsMouse ? Commons.Color.urgent : Qt.alpha(Commons.Color.popups.text, 0.20)
              border.width: 1
              Behavior on color { ColorAnimation { duration: Style.duration(120) } }

              Text {
                id: stopLiveTxt
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: "󰓛 " + strings.t("stop")
                color: stopLiveArea.containsMouse ? Commons.Color.urgent : Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }

              MouseArea {
                id: stopLiveArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.stopAllWork()
              }
            }
          }
        }

        Text {
          width: parent.width
          textFormat: Text.PlainText
          elide: Text.ElideRight
          text: root.liveStatus !== "" ? root.liveStatus : strings.t("title")
          color: Commons.Color.popups.text
          opacity: 0.74
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
        }
      }

      // ---------- STATE C: WORKING BACKGROUND (BG DISPLAY + WORKSPACE 8) ----------
      Column {
        visible: root.isWorkingBg
        width: parent.width
        spacing: Style.space(8)

        // Quiet task switcher tabs (only when 2+ background tasks exist)
        Flow {
          width: parent.width
          spacing: Style.space(6)
          visible: (root.unifiedBgTasks || []).length > 1

          Repeater {
            model: root.unifiedBgTasks
            delegate: Rectangle {
              required property var modelData
              readonly property bool selected: root.currentBgTask && root.currentBgTask.id === modelData.id
              radius: Style.space(6)
              color: selected ? Qt.alpha(root.accentColor, 0.18) : Qt.alpha(Commons.Color.popups.text, 0.05)
              border.color: selected ? root.accentColor : Qt.alpha(Commons.Color.popups.text, 0.20)
              border.width: 1
              width: Math.min(Style.space(170), tabTxt.implicitWidth + Style.space(14))
              height: tabTxt.implicitHeight + Style.space(8)

              Text {
                id: tabTxt
                anchors.centerIn: parent
                width: Math.min(implicitWidth, parent.width - Style.space(12))
                textFormat: Text.PlainText
                elide: Text.ElideRight
                text: modelData.title
                color: Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
                font.bold: selected
              }

              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: {
                  root.selectedTaskId = modelData.id
                  root.capturePreview()
                }
              }
            }
          }
        }

        // Live 16:10 refreshing preview frame
        Rectangle {
          width: parent.width
          height: Math.round(width * 0.60)
          radius: Style.space(6)
          clip: true
          color: Qt.rgba(0.04, 0.06, 0.10, 0.94)
          border.color: Qt.alpha(Commons.Color.popups.text, 0.18)
          border.width: 1

          Image {
            anchors.fill: parent
            anchors.margins: 1
            source: root.previewSource
            cache: false
            asynchronous: true
            smooth: true
            fillMode: Image.PreserveAspectFit
            visible: root.previewSource !== ""
          }

          Text {
            anchors.centerIn: parent
            visible: root.previewSource === ""
            textFormat: Text.PlainText
            text: strings.t("previewLoading")
            color: Commons.Color.popups.text
            opacity: 0.65
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
          }

          Rectangle {
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            anchors.margins: Style.space(6)
            radius: Style.space(4)
            color: Qt.rgba(0.04, 0.06, 0.10, 0.72)
            width: liveTagTxt.implicitWidth + Style.space(10)
            height: liveTagTxt.implicitHeight + Style.space(4)

            Text {
              id: liveTagTxt
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: strings.t("live")
              color: "#d4dce8"
              font.family: Style.font.family
              font.pixelSize: Math.max(9, Style.font.caption - 1)
            }
          }
        }

        // Single status line: green dot + title + right-aligned place
        Row {
          width: parent.width
          spacing: Style.space(8)

          Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(5)
            height: Style.space(5)
            radius: Style.space(3)
            color: root.accentColor
          }

          Text {
            anchors.verticalCenter: parent.verticalCenter
            width: Math.max(Style.space(90), parent.width - whereTxt.implicitWidth - Style.space(22))
            textFormat: Text.PlainText
            elide: Text.ElideRight
            text: root.currentBgTask ? root.currentBgTask.title : strings.t("noWindows")
            color: Commons.Color.popups.text
            font.family: Style.font.family
            font.pixelSize: Style.font.body
          }

          Text {
            id: whereTxt
            anchors.verticalCenter: parent.verticalCenter
            textFormat: Text.PlainText
            text: root.currentBgTask ? root.currentBgTask.where : ""
            color: Commons.Color.popups.text
            opacity: 0.66
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
          }
        }

        // Action row: Pop Out / Jump · Clean · Stop
        Row {
          width: parent.width
          spacing: Style.space(6)
          readonly property bool isSwarmTask: root.currentBgTask && root.currentBgTask.kind === "swarm"
          readonly property var actionsModel: isSwarmTask
            ? [
                { id: "primary", label: strings.t("jump"), danger: false },
                { id: "stop", label: strings.t("stop"), danger: true }
              ]
            : [
                { id: "primary", label: strings.t("popOut"), danger: false },
                { id: "clean", label: strings.t("clean"), danger: false },
                { id: "stop", label: strings.t("stop"), danger: true }
              ]

          Repeater {
            model: parent.actionsModel
            delegate: Rectangle {
              required property var modelData
              readonly property int cnt: parent.actionsModel.length
              width: Math.floor((cardCol.width - Style.space(6) * (cnt - 1)) / cnt)
              height: Style.space(28)
              radius: Style.space(6)
              color: bgBtnArea.containsMouse
                ? (modelData.danger ? Qt.alpha(Commons.Color.urgent, 0.16) : Qt.alpha(root.accentColor, 0.16))
                : Qt.alpha(Commons.Color.popups.text, 0.06)
              border.color: bgBtnArea.containsMouse
                ? (modelData.danger ? Commons.Color.urgent : root.accentColor)
                : Qt.alpha(Commons.Color.popups.text, 0.20)
              border.width: 1

              Behavior on color { ColorAnimation { duration: Style.duration(120) } }

              Text {
                anchors.centerIn: parent
                textFormat: Text.PlainText
                text: modelData.label
                color: (bgBtnArea.containsMouse && modelData.danger) ? Commons.Color.urgent : Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }

              MouseArea {
                id: bgBtnArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.runBgTaskAction(modelData.id)
              }
            }
          }
        }
      }

      // ---------- STATE D: NEEDS YOU (SAFETY GATE) ----------
      Column {
        visible: root.isNeedsYou
        width: parent.width
        spacing: Style.space(10)

        Row {
          width: parent.width
          spacing: Style.space(10)

          Text {
            textFormat: Text.PlainText
            text: "󰀦"
            color: root.warnColor
            font.family: Style.font.family
            font.pixelSize: Style.font.subtitle
          }

          Column {
            width: Math.max(Style.space(120), parent.width - Style.space(28))
            spacing: Style.space(3)

            Text {
              width: parent.width
              textFormat: Text.PlainText
              elide: Text.ElideRight
              text: root.safetyTitle !== "" ? root.safetyTitle : strings.t("safetyDefaultTitle")
              color: Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.body
              font.bold: true
            }

            Text {
              width: parent.width
              textFormat: Text.PlainText
              wrapMode: Text.Wrap
              text: root.safetyDetail !== "" ? root.safetyDetail : strings.t("safetyDefaultDetail")
              color: Commons.Color.popups.text
              opacity: 0.74
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
            }
          }
        }

        Row {
          width: parent.width
          spacing: Style.space(8)

          Rectangle {
            width: Math.floor((cardCol.width - Style.space(8)) / 2)
            height: Style.space(28)
            radius: Style.space(6)
            color: contArea.containsMouse ? Qt.darker(root.warnColor, 1.1) : root.warnColor
            border.color: root.warnColor
            border.width: 1
            Behavior on color { ColorAnimation { duration: Style.duration(120) } }

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: strings.t("continueAction")
              color: Commons.Color.popups.background
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.bold: true
            }

            MouseArea {
              id: contArea
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.answerSafety(true)
            }
          }

          Rectangle {
            width: Math.floor((cardCol.width - Style.space(8)) / 2)
            height: Style.space(28)
            radius: Style.space(6)
            color: stopSafeArea.containsMouse ? Qt.alpha(Commons.Color.urgent, 0.16) : Qt.alpha(Commons.Color.popups.text, 0.06)
            border.color: stopSafeArea.containsMouse ? Commons.Color.urgent : Qt.alpha(Commons.Color.popups.text, 0.20)
            border.width: 1
            Behavior on color { ColorAnimation { duration: Style.duration(120) } }

            Text {
              anchors.centerIn: parent
              textFormat: Text.PlainText
              text: strings.t("stop")
              color: stopSafeArea.containsMouse ? Commons.Color.urgent : Commons.Color.popups.text
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
            }

            MouseArea {
              id: stopSafeArea
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.answerSafety(false)
            }
          }
        }
      }

      // Inline action error (only when a command fails)
      Rectangle {
        width: parent.width
        visible: root.actionError !== ""
        radius: Style.space(6)
        color: Qt.alpha(Commons.Color.urgent, 0.12)
        border.color: Qt.alpha(Commons.Color.urgent, 0.55)
        border.width: 1
        implicitHeight: errTxt.implicitHeight + Style.space(10)

        Text {
          id: errTxt
          anchors.fill: parent
          anchors.margins: Style.space(5)
          textFormat: Text.PlainText
          wrapMode: Text.Wrap
          text: root.actionError
          color: Commons.Color.popups.text
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
        }
      }
    }
  }
}

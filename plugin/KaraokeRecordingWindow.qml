import QtQuick
import QtQuick.Layouts
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Window {
  id: window

  required property QtObject strings
  signal sessionDiscarded()
  signal profileUpdated(string name)
  signal openProfileRequested(string name)

  property string sessionPath: ""
  property string profileName: ""
  property string titleText: ""
  property real sessionDuration: 0
  property bool hasVocalGuide: false
  property bool hasInstrumental: false
  property bool instrumentalCompatible: false
  property int syncTransposed: 0
  property bool syncTempoDrift: false
  property string latencySource: "default"
  property bool micSilent: false

  property string listenMode: "mix"
  property string backingSource: "youtube"
  property string voiceProcessing: "natural"
  property int voiceVolume: 110
  property int backingVolume: 85
  property int latencyMs: 55
  property bool includeVoiceMp3: false

  property var analysis: null

  property real position: 0
  property real duration: 0
  property bool ready: false
  property bool paused: false
  property bool rendering: false
  property bool stopping: false
  property bool pendingRestart: false
  property real restartPosition: 0

  property string savedPath: ""
  property string savedVoicePath: ""
  property string savedProfileName: ""
  property string noticeKey: ""
  property string errorKey: ""

  readonly property bool playing: player.running
  readonly property bool busy: loader.running || exporter.running || discarder.running
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-mix.py")).replace(/^file:\/\//, ""))
  readonly property string profileScriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-profile.py")).replace(/^file:\/\//, ""))
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(500)
  readonly property int cardHeight: Math.ceil(contents.implicitHeight + margin * 2)

  title: strings.t("guide.record-review-title")
  flags: Qt.Dialog
  color: Commons.Color.popups.background
  width: cardWidth
  minimumWidth: cardWidth
  maximumWidth: cardWidth
  height: cardHeight
  minimumHeight: cardHeight
  maximumHeight: cardHeight

  onClosing: stopPreview()

  function formatTime(seconds) {
    if (seconds < 0) return "0:00"
    const whole = Math.floor(Math.max(0, seconds))
    return Math.floor(whole / 60) + ":" + String(whole % 60).padStart(2, "0")
  }

  function analysisHeadline() {
    if (analyzer.running) return window.strings.t("guide.analysis-running")
    if (!analysis || !analysis.ok) return ""
    const modeLabel = analysis.scoreMode === "guide"
      ? window.strings.t("guide.analysis-vs-guide")
      : window.strings.t("guide.analysis-chromatic")
    return window.strings.t("guide.analysis-summary")
      .arg(Math.round(analysis.score))
      .arg(modeLabel)
      .arg(analysis.lowestNote + "–" + analysis.highestNote)
      .arg(analysis.medianNote)
  }

  function analysisDetail() {
    if (!analysis || !analysis.ok) return ""
    const parts = []
    const regs = analysis.registers || {}
    if (regs.low) parts.push(window.strings.t("guide.analysis-reg-low").arg(regs.low.range).arg(Math.round(regs.low.meanAbsCents)))
    if (regs.mid) parts.push(window.strings.t("guide.analysis-reg-mid").arg(regs.mid.range).arg(Math.round(regs.mid.meanAbsCents)))
    if (regs.high) parts.push(window.strings.t("guide.analysis-reg-high").arg(regs.high.range).arg(Math.round(regs.high.meanAbsCents)))
    const gc = analysis.guideComparison
    if (gc && gc.octaveShift === 1) parts.push(window.strings.t("guide.analysis-oct-up"))
    if (gc && gc.octaveShift === -1) parts.push(window.strings.t("guide.analysis-oct-down"))
    return parts.join("  ·  ")
  }

  function openSession(path, activeProfile) {
    stopPreview()
    sessionPath = path
    profileName = typeof activeProfile === "string" ? activeProfile : ""
    titleText = ""
    sessionDuration = 0
    hasVocalGuide = false
    hasInstrumental = false
    instrumentalCompatible = false
    syncTransposed = 0
    syncTempoDrift = false
    latencySource = "default"
    micSilent = false
    listenMode = "mix"
    backingSource = "youtube"
    voiceProcessing = "natural"
    voiceVolume = 110
    backingVolume = 85
    latencyMs = 55
    analysis = null
    position = 0
    duration = 0
    savedPath = ""
    savedVoicePath = ""
    savedProfileName = ""
    noticeKey = ""
    errorKey = ""

    loader.command = ["/usr/bin/python3", "-B", scriptPath, "info", path]
    loader.running = true
    show()
    raise()
    requestActivate()
  }

  function runAnalysis() {
    if (sessionPath === "" || analyzer.running) return
    analyzer.command = [
      "/usr/bin/python3", "-B", profileScriptPath, "analyze-session",
      "--latency-ms", String(latencyMs), sessionPath
    ]
    analyzer.running = true
  }

  function mixArgs(action, extraArgs) {
    const args = [
      "/usr/bin/python3", "-B", scriptPath, action,
      "--mode", listenMode,
      "--backing-source", backingSource,
      "--voice-processing", voiceProcessing,
      "--voice-volume", String(voiceVolume),
      "--backing-volume", String(backingVolume),
      "--latency-ms", String(latencyMs),
    ]
    if (extraArgs && extraArgs.length) {
      for (let i = 0; i < extraArgs.length; i++) args.push(extraArgs[i])
    }
    args.push(sessionPath)
    return args
  }

  function startPreview(fromPos) {
    if (sessionPath === "" || busy) return
    errorKey = ""
    ready = false
    paused = false
    rendering = true
    stopping = false
    const startAt = typeof fromPos === "number" && fromPos > 0.1 ? fromPos : 0
    player.command = mixArgs("play", startAt > 0 ? ["--start", String(startAt)] : [])
    player.running = true
  }

  function stopPreview() {
    repreviewTimer.stop()
    pendingRestart = false
    if (!player.running || stopping) return
    stopping = true
    if (ready) player.write(JSON.stringify({ action: "stop" }) + "\n")
    else player.signal(15)
  }

  function scheduleRepreview() {
    savedPath = ""
    savedVoicePath = ""
    savedProfileName = ""
    noticeKey = ""
    if (player.running) repreviewTimer.restart()
  }

  function sendControl(action, pos) {
    if (player.running && ready && !stopping)
      player.write(JSON.stringify({ action, position: pos }) + "\n")
  }

  function saveMp3() {
    if (sessionPath === "" || busy) return
    errorKey = ""
    noticeKey = ""
    savedPath = ""
    savedVoicePath = ""
    savedProfileName = ""
    const extra = []
    if (includeVoiceMp3) extra.push("--include-voice")
    if (profileName !== "") {
      extra.push("--profile", profileName)
    }
    exporter.command = mixArgs("export", extra)
    exporter.running = true
  }

  function saveLatencyDefault() {
    if (calibrator.running) return
    noticeKey = ""
    calibrator.command = ["/usr/bin/python3", "-B", scriptPath, "save-latency", String(latencyMs)]
    calibrator.running = true
  }

  function discard() {
    if (sessionPath === "" || busy) return
    stopPreview()
    discarder.command = ["/usr/bin/python3", "-B", scriptPath, "discard", sessionPath]
    discarder.running = true
  }

  Timer {
    id: repreviewTimer
    interval: 350
    onTriggered: {
      if (!player.running) return
      window.restartPosition = window.position
      window.pendingRestart = true
      window.stopping = true
      if (window.ready) player.write(JSON.stringify({ action: "stop" }) + "\n")
      else player.signal(15)
    }
  }

  Process {
    id: loader
    stdout: StdioCollector { id: infoOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        window.errorKey = "guide.record-missing"
        return
      }
      const data = JSON.parse(infoOut.text)
      if (data.error) {
        window.errorKey = data.error
        return
      }
      const s = data.session || {}
      window.titleText = s.title || ""
      if (typeof s.profileName === "string" && s.profileName !== "") window.profileName = s.profileName
      window.sessionDuration = typeof s.duration === "number" ? s.duration : 0
      window.duration = window.sessionDuration
      window.hasVocalGuide = typeof s.vocalGuidePath === "string" && s.vocalGuidePath !== ""
      window.hasInstrumental = typeof s.instrumentalPath === "string" && s.instrumentalPath !== ""
      window.instrumentalCompatible = !!s.instrumentalCompatible
      window.syncTransposed = typeof s.syncTransposed === "number" ? s.syncTransposed : 0
      window.syncTempoDrift = !!s.syncTempoDrift
      window.latencyMs = typeof s.detectedLatencyMs === "number" ? s.detectedLatencyMs : 55
      window.latencySource = s.latencySource || "default"
      window.micSilent = !!s.micSilent
      if (!window.micSilent) window.runAnalysis()
    }
  }

  Process {
    id: analyzer
    stdout: StdioCollector { id: analysisOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) return
      try {
        const payload = JSON.parse(analysisOut.text)
        if (payload.analysis) window.analysis = payload.analysis
      } catch (_err) {}
    }
  }

  Process {
    id: player
    stdinEnabled: true
    stdout: SplitParser {
      onRead: function(line) {
        const event = JSON.parse(line)
        if (event.error) window.errorKey = event.error
        if (event.ready) {
          window.ready = true
          window.rendering = false
        }
        if (typeof event.duration === "number") window.duration = event.duration
        if (typeof event.position === "number") window.position = event.position
        if (typeof event.paused === "boolean") window.paused = event.paused
      }
    }
    onExited: function(exitCode) {
      const shouldRestart = window.pendingRestart
      const pos = window.restartPosition
      window.pendingRestart = false
      window.ready = false
      window.rendering = false
      window.stopping = false
      if (shouldRestart) {
        window.startPreview(pos)
        return
      }
      if (exitCode !== 0 && window.errorKey === "") window.errorKey = "guide.record-mix-error"
      window.position = 0
    }
  }

  Process {
    id: exporter
    stdout: StdioCollector { id: exportOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        window.errorKey = "guide.record-save-error"
        return
      }
      const data = JSON.parse(exportOut.text)
      if (data.error) {
        window.errorKey = data.error
        return
      }
      window.savedPath = data.saved || ""
      window.savedVoicePath = data.savedVoice || ""
      window.savedProfileName = data.profileName || ""
      if (window.savedProfileName !== "") window.profileUpdated(window.savedProfileName)
    }
  }

  Process {
    id: calibrator
    onExited: function(exitCode) {
      if (exitCode === 0) window.noticeKey = "guide.record-latency-saved"
    }
  }

  Process {
    id: discarder
    onExited: function(exitCode) {
      if (exitCode === 0) {
        window.sessionDiscarded()
        window.close()
      }
    }
  }

  Shortcut {
    sequence: "Escape"
    onActivated: window.close()
  }

  component ReviewText: Text {
    textFormat: Text.PlainText
    color: Commons.Color.popups.text
    font.family: Commons.Style.font.family
    font.pixelSize: Commons.Style.font.body
  }

  ColumnLayout {
    id: contents
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.top: parent.top
    anchors.margins: window.margin
    spacing: Commons.Style.space(11)

    RowLayout {
      Layout.fillWidth: true
      ColumnLayout {
        Layout.fillWidth: true
        spacing: Commons.Style.space(2)
        ReviewText {
          Layout.fillWidth: true
          text: window.profileName !== ""
                ? window.strings.t("guide.record-review-title") + " · " + window.profileName
                : window.strings.t("guide.record-review-title")
          font.pixelSize: Commons.Style.font.subtitle
          font.bold: true
        }
        ReviewText {
          Layout.fillWidth: true
          visible: window.titleText !== ""
          elide: Text.ElideRight
          opacity: 0.78
          font.pixelSize: Commons.Style.font.bodySmall
          text: window.titleText + " · " + window.formatTime(window.sessionDuration)
        }
      }
      Ui.Button {
        text: window.strings.t("guide.close")
        focusable: true
        bordered: true
        onClicked: window.close()
      }
    }

    ReviewText {
      Layout.fillWidth: true
      visible: window.micSilent
      wrapMode: Text.WordWrap
      font.bold: true
      text: window.strings.t("guide.record-mic-silent")
    }

    ColumnLayout {
      Layout.fillWidth: true
      visible: analyzer.running || (window.analysis !== null && window.analysis.ok)
      spacing: Commons.Style.space(3)

      ReviewText {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        font.bold: true
        text: window.analysisHeadline()
      }

      ReviewText {
        Layout.fillWidth: true
        visible: window.analysisDetail() !== ""
        wrapMode: Text.WordWrap
        font.pixelSize: Commons.Style.font.bodySmall
        opacity: 0.8
        text: window.analysisDetail()
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(4)

      ReviewText {
        text: window.strings.t("guide.record-listen-mode")
        font.pixelSize: Commons.Style.font.bodySmall
        font.bold: true
      }

      Ui.ButtonGroup {
        options: window.hasVocalGuide ? [
          { value: "mix", label: window.strings.t("guide.record-mode-mix") },
          { value: "voice", label: window.strings.t("guide.record-mode-voice") },
          { value: "compare", label: window.strings.t("guide.record-mode-compare") }
        ] : [
          { value: "mix", label: window.strings.t("guide.record-mode-mix") },
          { value: "voice", label: window.strings.t("guide.record-mode-voice") }
        ]
        value: window.listenMode
        enabled: !window.busy
        onChanged: function(value) {
          if (value === window.listenMode) return
          window.listenMode = value
          window.scheduleRepreview()
        }
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      visible: window.hasInstrumental && window.listenMode !== "voice"
      spacing: Commons.Style.space(4)

      ReviewText {
        text: window.strings.t("guide.record-backing-source")
        font.pixelSize: Commons.Style.font.bodySmall
        font.bold: true
      }

      Ui.ButtonGroup {
        options: [
          { value: "youtube", label: window.strings.t("guide.record-backing-youtube") },
          { value: "instrumental", label: window.strings.t("guide.record-backing-studio") }
        ]
        value: window.backingSource
        enabled: !window.busy && window.instrumentalCompatible
        onChanged: function(value) {
          if (value === window.backingSource) return
          window.backingSource = value
          window.scheduleRepreview()
        }
      }

      ReviewText {
        Layout.fillWidth: true
        visible: !window.instrumentalCompatible
        wrapMode: Text.WordWrap
        font.pixelSize: Commons.Style.font.bodySmall
        opacity: 0.75
        text: window.strings.t("guide.record-studio-incompatible")
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(12)

      ColumnLayout {
        spacing: Commons.Style.space(4)
        ReviewText {
          text: window.strings.t("guide.record-voice-style")
          font.pixelSize: Commons.Style.font.bodySmall
          font.bold: true
        }
        Ui.ButtonGroup {
          options: [
            { value: "natural", label: window.strings.t("guide.record-style-natural") },
            { value: "raw", label: window.strings.t("guide.record-style-raw") }
          ]
          value: window.voiceProcessing
          enabled: !window.busy
          onChanged: function(value) {
            if (value === window.voiceProcessing) return
            window.voiceProcessing = value
            window.scheduleRepreview()
          }
        }
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(18)

      Ui.NumberField {
        enabled: !window.busy
        label: window.strings.t("guide.record-voice-vol")
        fieldWidth: Commons.Style.space(86)
        from: 0
        to: 200
        stepSize: 5
        value: window.voiceVolume
        onModified: function(value) {
          window.voiceVolume = value
          window.scheduleRepreview()
        }
      }

      Ui.NumberField {
        enabled: !window.busy && window.listenMode !== "voice"
        label: window.strings.t("guide.record-backing-vol")
        fieldWidth: Commons.Style.space(86)
        from: 0
        to: 150
        stepSize: 5
        value: window.backingVolume
        onModified: function(value) {
          window.backingVolume = value
          window.scheduleRepreview()
        }
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(12)

      Ui.NumberField {
        enabled: !window.busy
        label: window.strings.t("guide.record-latency")
        fieldWidth: Commons.Style.space(98)
        from: -300
        to: 300
        stepSize: 5
        value: window.latencyMs
        onModified: function(value) {
          window.latencyMs = value
          window.scheduleRepreview()
        }
      }

      Ui.Button {
        text: window.strings.t("guide.record-save-latency")
        enabled: !window.busy && !calibrator.running
        focusable: true
        bordered: true
        onClicked: window.saveLatencyDefault()
      }
    }

    ReviewText {
      Layout.fillWidth: true
      wrapMode: Text.WordWrap
      font.pixelSize: Commons.Style.font.bodySmall
      opacity: 0.75
      text: window.strings.t(window.latencySource === "auto"
                             ? "guide.record-latency-auto-help"
                             : "guide.record-latency-default-help")
    }

    RowLayout {
      Layout.fillWidth: true
      enabled: window.ready && !window.stopping && window.duration > 0

      ReviewText { text: window.formatTime(window.position) }

      Ui.PanelSlider {
        Layout.fillWidth: true
        Layout.preferredHeight: implicitHeight
        minimum: 0
        maximum: Math.max(1, window.duration)
        value: window.position
        onReleased: function(pos) { window.sendControl("seek", pos) }
      }

      ReviewText { text: window.formatTime(window.duration) }
    }

    RowLayout {
      Layout.fillWidth: true

      Ui.Button {
        text: window.strings.t(window.playing
                              ? (window.paused ? "guide.resume" : "guide.pause")
                              : "guide.record-listen")
        enabled: !window.busy && (!window.playing || (window.ready && !window.stopping))
        focusable: true
        bordered: true
        onClicked: {
          if (window.playing) window.sendControl("pause")
          else window.startPreview(0)
        }
      }

      Ui.Button {
        visible: window.playing
        text: window.strings.t("guide.stop")
        enabled: !window.stopping
        focusable: true
        bordered: true
        onClicked: window.stopPreview()
      }

      ReviewText {
        Layout.fillWidth: true
        visible: window.rendering || exporter.running
        wrapMode: Text.WordWrap
        text: window.strings.t(exporter.running ? "guide.record-exporting" : "guide.record-rendering")
      }
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(10)

      Ui.Button {
        text: window.strings.t("guide.record-save-mp3")
        selected: true
        enabled: !window.busy && window.sessionPath !== ""
        focusable: true
        bordered: true
        onClicked: window.saveMp3()
      }

      Ui.Button {
        text: window.strings.t(window.includeVoiceMp3
                              ? "guide.record-include-voice-on"
                              : "guide.record-include-voice-off")
        selected: window.includeVoiceMp3
        enabled: !window.busy
        focusable: true
        bordered: true
        onClicked: window.includeVoiceMp3 = !window.includeVoiceMp3
      }

      Item { Layout.fillWidth: true }

      Ui.Button {
        text: window.strings.t("guide.record-discard")
        enabled: !window.busy && window.sessionPath !== ""
        focusable: true
        bordered: true
        onClicked: window.discard()
      }
    }

    RowLayout {
      Layout.fillWidth: true
      visible: window.savedPath !== ""

      ReviewText {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: window.savedProfileName !== ""
              ? window.strings.t("guide.record-saved-profile").arg(window.savedProfileName).arg(window.savedPath.split("/").pop())
              : window.strings.t("guide.record-saved").arg(window.savedPath.split("/").pop())
      }

      Ui.Button {
        visible: window.savedProfileName !== ""
        text: window.strings.t("guide.profile-open")
        focusable: true
        bordered: true
        onClicked: window.openProfileRequested(window.savedProfileName)
      }
    }

    ReviewText {
      Layout.fillWidth: true
      visible: window.noticeKey !== ""
      wrapMode: Text.WordWrap
      opacity: 0.85
      text: visible ? window.strings.t(window.noticeKey) : ""
    }

    ReviewText {
      Layout.fillWidth: true
      visible: window.errorKey !== ""
      wrapMode: Text.WordWrap
      text: visible ? window.strings.t(window.errorKey) : ""
    }
  }
}

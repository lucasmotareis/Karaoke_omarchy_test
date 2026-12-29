import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Scope {
  id: guide

  property color foreground: Commons.Color.foreground
  property string fontFamily: Commons.Style.font.family
  property string sourceMode: "files"
  property string instrumental: ""
  property string vocal: ""
  property string backingLink: ""
  property string originalLink: ""
  property string backingCue: ""
  property string originalCue: ""
  property string localBackingCue: ""
  property string localVocalCue: ""
  property bool youtubeGuideFile: false
  property var outputs: []
  property string headset: ""
  property int volume: 50
  property int delay: 0
  property real position: 0
  property real duration: 0
  property bool ready: false
  property bool paused: false
  property bool stopping: false
  property string errorKey: ""
  property real webBacking: -1
  property real webOriginal: -1
  property bool webCanSync: false
  property string webNotice: ""
  property string syncStage: ""
  property string syncNotice: ""
  property real syncOffset: 0
  property real syncedBackingDuration: 0
  property string syncedMapPath: ""
  property string syncedPairKey: ""
  property bool cuesAutoFilled: false
  property bool autoStartAfterSync: false
  property bool syncCancelling: false
  property string delayHeadsetLoaded: ""

  readonly property bool active: player.running
  readonly property bool syncing: syncer.running
  readonly property bool busy: active || syncing
  readonly property bool discovering: devices.running
  readonly property bool youtubeMode: sourceMode === "youtube"
  readonly property bool hasTracks: youtubeMode
                                    ? (backingLink.trim() !== "" || instrumental !== "") &&
                                      (youtubeGuideFile ? vocal !== "" : originalLink.trim() !== "")
                                    : instrumental !== "" && vocal !== ""
  readonly property bool canSync: !active && !syncing && hasTracks
  readonly property bool canPlay: !active && !syncing && !discovering && headset !== "" && hasTracks
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-guide.py")).replace(/^file:\/\//, ""))
  readonly property string syncScriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-sync.py")).replace(/^file:\/\//, ""))

  signal opening()
  signal playbackReady()

  onDelayChanged: pushYouTubeConfig()
  onHeadsetChanged: applyHeadsetDelay()

  function applyHeadsetDelay() {
    if (headset === "" || headset === delayHeadsetLoaded) return
    const match = outputs.find(row => row.value === headset)
    if (match && typeof match.delay === "number") {
      delayHeadsetLoaded = headset
      delay = match.delay
    }
  }

  function setUserDelay(value) {
    delay = value
    if (headset !== "") {
      delayHeadsetLoaded = headset
      delaySaveTimer.restart()
    }
  }

  function open() {
    opening()
    window.show()
    window.raise()
    window.requestActivate()
  }

  function refreshOutputs() {
    if (!devices.running && !active) devices.running = true
  }

  function clearSyncStatus() {
    syncNotice = ""
    syncedPairKey = ""
    syncedBackingDuration = 0
    syncedMapPath = ""
    if (cuesAutoFilled) {
      backingCue = ""
      originalCue = ""
      localBackingCue = ""
      localVocalCue = ""
      cuesAutoFilled = false
    }
  }

  function currentPairKey() {
    if (youtubeMode) {
      const backingIsFile = backingLink.trim() === ""
      const b = backingIsFile ? "f:" + instrumental : "u:" + backingLink.trim()
      const o = youtubeGuideFile ? "f:" + vocal : "u:" + originalLink.trim()
      return "youtube|" + b + "|" + o
    }
    return "files|f:" + instrumental + "|f:" + vocal
  }

  function useVocalFile(path) {
    vocal = path
    youtubeGuideFile = true
    errorKey = ""
    clearSyncStatus()
  }

  function autoSync(launchAfter) {
    if (!canSync) return
    errorKey = ""
    syncNotice = ""
    autoStartAfterSync = !!launchAfter
    syncCancelling = false
    const backingIsFile = !youtubeMode || backingLink.trim() === ""
    const originalIsFile = !youtubeMode || youtubeGuideFile
    syncStage = (!backingIsFile || !originalIsFile) ? "guide.sync-downloading" : "guide.sync-analyzing"
    const args = ["/usr/bin/python3", "-B", syncScriptPath]
    if (backingIsFile) args.push("--backing-file")
    if (originalIsFile) args.push("--original-file")
    args.push(
      "--backing", backingIsFile ? instrumental : backingLink.trim(),
      "--original", originalIsFile ? vocal : originalLink.trim()
    )
    syncer.command = args
    syncer.running = true
  }

  function cancelSync() {
    if (!syncing || syncCancelling) return
    syncCancelling = true
    autoStartAfterSync = false
    syncer.signal(15)
  }

  function start() {
    if (!canPlay) return
    const cuesBlank = youtubeMode
      ? backingCue.trim() === "" && originalCue.trim() === ""
      : localBackingCue.trim() === "" && localVocalCue.trim() === ""
    if (cuesBlank && syncedPairKey !== currentPairKey()) {
      autoSync(true)
      return
    }
    launchPlayback()
  }

  function launchPlayback() {
    if (!canPlay) return
    errorKey = ""
    ready = false
    paused = false
    position = 0
    duration = 0
    webBacking = -1
    webOriginal = -1
    webCanSync = false
    webNotice = ""
    const command = ["/usr/bin/python3", "-B", scriptPath]
    const backingIsFile = backingLink.trim() === ""
    const samePair = syncedPairKey === currentPairKey()
    const hasDuration = syncedBackingDuration > 0 && samePair
    const hasMap = syncedMapPath !== "" && samePair
    player.command = youtubeMode ? command.concat(
      ["youtube", "--backing-cue", backingCue, "--original-cue", originalCue,
       "--delay", String(delay)],
      hasDuration ? ["--backing-duration", String(syncedBackingDuration)] : [],
      hasMap ? ["--sync-map", syncedMapPath] : [],
      backingIsFile ? ["--backing-file"] : [],
      youtubeGuideFile ? ["--original-file"] : [],
      ["--", headset, backingIsFile ? instrumental : backingLink, youtubeGuideFile ? vocal : originalLink]
    ) : command.concat([
      "play",
      "--volume", String(volume), "--delay", String(delay),
      "--backing-cue", localBackingCue, "--original-cue", localVocalCue,
      "--", headset, instrumental, vocal
    ])
    player.running = true
  }

  function stop() {
    if (!active || stopping) return
    stopping = true
    player.signal(15)
  }

  function controlPlayback(action, position) {
    if (active && ready && !stopping)
      player.write(JSON.stringify({ action, position }) + "\n")
  }

  function syncYouTube(action) {
    if (active && ready && webCanSync && !stopping)
      player.write(JSON.stringify({ action, backingCue, originalCue, delay }) + "\n")
  }

  function pushYouTubeConfig() {
    if (active && ready && youtubeMode && !stopping)
      player.write(JSON.stringify({ action: "youtube-config", backingCue, originalCue, delay }) + "\n")
  }

  Commons.Translations {
    id: translations
    directory: Qt.resolvedUrl("i18n")
  }

  Commons.ShellIpc {
    target: "omarchy.audio.guide"
    function open(): void { guide.open() }
  }

  KaraokeGuideWindow {
    id: window
    controller: guide
    strings: translations
    onVisibleChanged: if (visible) guide.refreshOutputs()
    onClosing: {
      guide.cancelSync()
      guide.stop()
    }
  }

  Process {
    id: devices
    command: ["/usr/bin/python3", "-B", guide.scriptPath, "devices"]
    stdout: StdioCollector { id: deviceResponse }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        guide.outputs = []
        guide.headset = ""
        guide.errorKey = "guide.devices-error"
        return
      }
      guide.outputs = JSON.parse(deviceResponse.text).devices
      if (guide.errorKey === "guide.devices-error") guide.errorKey = ""
      if (!guide.outputs.some(row => row.value === guide.headset))
        guide.headset = guide.outputs.length === 1 ? guide.outputs[0].value : ""
      guide.applyHeadsetDelay()
    }
  }

  Timer {
    id: delaySaveTimer
    interval: 400
    onTriggered: {
      if (guide.headset === "") return
      if (delaySaver.running) {
        delaySaveTimer.restart()
        return
      }
      delaySaver.command = ["/usr/bin/python3", "-B", guide.scriptPath, "save-delay", guide.headset, String(guide.delay)]
      delaySaver.running = true
    }
  }

  Process { id: delaySaver }

  Process {
    id: syncer
    onStarted: if (guide.syncCancelling) signal(15)
    stdout: SplitParser {
      onRead: function(line) {
        const event = JSON.parse(line)
        if (event.stage) guide.syncStage = event.stage
        if (event.error) guide.errorKey = event.error
        if (typeof event.backingCue === "string" && typeof event.originalCue === "string") {
          if (guide.youtubeMode) {
            guide.backingCue = event.backingCue
            guide.originalCue = event.originalCue
          } else {
            guide.localBackingCue = event.backingCue
            guide.localVocalCue = event.originalCue
          }
          guide.syncOffset = typeof event.offset === "number" ? event.offset : 0
          guide.syncedBackingDuration = typeof event.backingDuration === "number" ? event.backingDuration : 0
          guide.syncedMapPath = typeof event.syncMapPath === "string" ? event.syncMapPath : ""
          guide.syncedPairKey = guide.currentPairKey()
          guide.cuesAutoFilled = true
          if (event.tempoDrift) guide.syncNotice = "guide.sync-tempo-drift"
          else if (guide.syncOffset <= -0.05) guide.syncNotice = "guide.sync-wait"
          else if (guide.syncOffset >= 0.05) guide.syncNotice = "guide.sync-advance"
          else guide.syncNotice = "guide.sync-aligned"
        }
      }
    }
    onExited: function(exitCode) {
      const shouldStart = guide.autoStartAfterSync
      const wasCancelling = guide.syncCancelling
      guide.autoStartAfterSync = false
      guide.syncCancelling = false
      guide.syncStage = ""
      if (wasCancelling) return
      if (exitCode === 0 && guide.syncedPairKey === guide.currentPairKey()) {
        if (shouldStart && guide.canPlay) guide.launchPlayback()
        return
      }
      if (guide.errorKey === "") guide.errorKey = "guide.sync-error"
    }
  }

  Process {
    id: player
    stdinEnabled: true
    stdout: SplitParser {
      onRead: function(line) {
        const event = JSON.parse(line)
        if (event.error) guide.errorKey = event.error
        if (event.ready) {
          guide.ready = true
          guide.playbackReady()
        }
        if (typeof event.duration === "number") guide.duration = event.duration
        if (typeof event.position === "number") guide.position = event.position
        if (typeof event.paused === "boolean") guide.paused = event.paused
        if (event.webBacking !== undefined) guide.webBacking = event.webBacking === null ? -1 : event.webBacking
        if (event.webOriginal !== undefined) guide.webOriginal = event.webOriginal === null ? -1 : event.webOriginal
        if (typeof event.webCanSync === "boolean") guide.webCanSync = event.webCanSync
        if (typeof event.webNotice === "string") guide.webNotice = event.webNotice
      }
    }
    onExited: function(exitCode) {
      if (exitCode !== 0 && !guide.stopping && guide.errorKey === "") guide.errorKey = "guide.playback"
      guide.ready = false
      guide.stopping = false
      guide.position = 0
      guide.webCanSync = false
      if (window.visible && guide.errorKey === "guide.headset-lost") guide.refreshOutputs()
    }
  }

  property Component control: Component {
    Ui.Button {
      objectName: "karaoke-voice-guide"
      fontFamily: guide.fontFamily
      foreground: guide.foreground
      text: translations.t("guide.title")
      selected: guide.active || guide.syncing
      bordered: true
      leftAlign: true
      focusable: true
      onClicked: guide.open()
    }
  }
}

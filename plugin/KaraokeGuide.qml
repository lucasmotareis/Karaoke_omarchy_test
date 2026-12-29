import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Scope {
  id: guide

  property color foreground: Commons.Color.foreground
  property string fontFamily: Commons.Style.font.family
  property string sourceMode: "youtube"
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
  property string guidesFolder: ""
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
  property int syncTransposed: 0
  property bool syncTempoDrift: false
  property real syncedBackingDuration: 0
  property string syncedMapPath: ""
  property string syncedPairKey: ""
  property bool cuesAutoFilled: false
  property bool autoStartAfterSync: false
  property bool syncCancelling: false
  property string delayHeadsetLoaded: ""

  property var profiles: []
  property string activeProfile: ""

  property bool recordEnabled: false
  property bool recordingActive: false
  property int recordingSeconds: 0
  property string recordingStage: ""
  property string lastRecordingSession: ""

  readonly property bool active: player.running
  readonly property bool syncing: syncer.running
  readonly property bool busy: active || syncing
  readonly property bool discovering: devices.running
  readonly property bool youtubeMode: true
  readonly property bool hasTracks: (backingLink.trim() !== "" || instrumental !== "") &&
                                    (youtubeGuideFile ? vocal !== "" : originalLink.trim() !== "")
  readonly property bool canSync: !active && !syncing && hasTracks
  readonly property bool canPlay: !active && !syncing && !discovering && headset !== "" && hasTracks
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-guide.py")).replace(/^file:\/\//, ""))
  readonly property string syncScriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-sync.py")).replace(/^file:\/\//, ""))
  readonly property string profileScriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-profile.py")).replace(/^file:\/\//, ""))

  signal opening()
  signal playbackReady()
  signal recordingReady(string sessionPath)

  onDelayChanged: pushYouTubeConfig()
  onHeadsetChanged: applyHeadsetDelay()

  function toProfileOptions(list) {
    if (!Array.isArray(list)) return []
    return list.map(function(row) {
      const count = row.songsCount || 0
      const suffix = count > 0 ? " (" + count + ")" : ""
      return { value: row.name, label: row.name + suffix }
    })
  }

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

  function refreshProfiles() {
    if (!profileListProc.running) {
      profileListProc.command = ["/usr/bin/python3", "-B", profileScriptPath, "list"]
      profileListProc.running = true
    }
  }

  function selectProfile(name) {
    if (name === activeProfile) return
    activeProfile = name
    if (!profileSelectProc.running) {
      profileSelectProc.command = ["/usr/bin/python3", "-B", profileScriptPath, "select", name]
      profileSelectProc.running = true
    }
  }

  function createProfile(name) {
    const trimmed = name.trim()
    if (trimmed === "" || profileCreateProc.running) return
    profileCreateProc.command = ["/usr/bin/python3", "-B", profileScriptPath, "create", trimmed]
    profileCreateProc.running = true
  }

  function clearSyncStatus() {
    syncNotice = ""
    syncedPairKey = ""
    syncedBackingDuration = 0
    syncedMapPath = ""
    syncTransposed = 0
    syncTempoDrift = false
    if (cuesAutoFilled) {
      backingCue = ""
      originalCue = ""
      cuesAutoFilled = false
    }
  }

  function currentPairKey() {
    const backingIsFile = backingLink.trim() === ""
    const b = backingIsFile ? "f:" + instrumental : "u:" + backingLink.trim()
    const o = youtubeGuideFile ? "f:" + vocal : "u:" + originalLink.trim()
    return "youtube|" + b + "|" + o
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
    const backingIsFile = backingLink.trim() === ""
    const originalIsFile = youtubeGuideFile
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
    const cuesBlank = backingCue.trim() === "" && originalCue.trim() === ""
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
    recordingActive = false
    recordingSeconds = 0
    recordingStage = ""

    const command = ["/usr/bin/python3", "-B", scriptPath]
    const backingIsFile = backingLink.trim() === ""
    const samePair = syncedPairKey === currentPairKey()
    const hasDuration = syncedBackingDuration > 0 && samePair
    const hasMap = syncedMapPath !== "" && samePair

    const args = [
      "youtube",
      "--backing-cue", backingCue,
      "--original-cue", originalCue,
      "--delay", String(delay),
    ]
    if (hasDuration) args.push("--backing-duration", String(syncedBackingDuration))
    if (hasMap) args.push("--sync-map", syncedMapPath)
    if (backingIsFile) args.push("--backing-file")
    if (youtubeGuideFile) args.push("--original-file")
    if (recordEnabled) {
      args.push("--record")
      if (activeProfile !== "") args.push("--profile", activeProfile)
      if (samePair) {
        args.push("--sync-offset", String(syncOffset))
        args.push("--sync-transposed", String(syncTransposed))
        if (syncTempoDrift) args.push("--sync-tempo-drift")
      }
    }
    args.push("--", headset, backingIsFile ? instrumental : backingLink, youtubeGuideFile ? vocal : originalLink)

    player.command = command.concat(args)
    player.running = true
  }

  function stop() {
    if (!active || stopping) return
    stopping = true
    if (ready) {
      player.write(JSON.stringify({ action: "stop" }) + "\n")
      stopFallbackTimer.restart()
    } else {
      player.signal(15)
    }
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
    if (active && ready && !stopping)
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

  Timer {
    id: stopFallbackTimer
    interval: 6000
    onTriggered: if (player.running) player.signal(15)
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
      const payload = JSON.parse(deviceResponse.text)
      guide.outputs = payload.devices
      if (typeof payload.guidesFolder === "string") guide.guidesFolder = payload.guidesFolder
      if (Array.isArray(payload.profiles)) guide.profiles = guide.toProfileOptions(payload.profiles)
      if (typeof payload.activeProfile === "string") guide.activeProfile = payload.activeProfile
      if (guide.errorKey === "guide.devices-error") guide.errorKey = ""
      if (!guide.outputs.some(row => row.value === guide.headset))
        guide.headset = guide.outputs.length === 1 ? guide.outputs[0].value : ""
      guide.applyHeadsetDelay()
    }
  }

  Process {
    id: profileListProc
    stdout: StdioCollector { id: profileListOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) return
      const payload = JSON.parse(profileListOut.text)
      if (Array.isArray(payload.profiles)) guide.profiles = guide.toProfileOptions(payload.profiles)
      if (typeof payload.active === "string" && payload.active !== "") guide.activeProfile = payload.active
    }
  }

  Process {
    id: profileCreateProc
    stdout: StdioCollector { id: profileCreateOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) return
      const payload = JSON.parse(profileCreateOut.text)
      if (Array.isArray(payload.profiles)) guide.profiles = guide.toProfileOptions(payload.profiles)
      if (typeof payload.active === "string") guide.activeProfile = payload.active
    }
  }

  Process { id: profileSelectProc }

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
          guide.backingCue = event.backingCue
          guide.originalCue = event.originalCue
          guide.syncOffset = typeof event.offset === "number" ? event.offset : 0
          guide.syncTransposed = typeof event.transposed === "number" ? event.transposed : 0
          guide.syncTempoDrift = !!event.tempoDrift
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
        if (typeof event.recordingActive === "boolean") guide.recordingActive = event.recordingActive
        if (typeof event.recordingSeconds === "number") guide.recordingSeconds = event.recordingSeconds
        if (typeof event.recordingStage === "string") guide.recordingStage = event.recordingStage
        if (typeof event.recording === "string" && event.recording !== "") {
          guide.lastRecordingSession = event.recording
          guide.recordingReady(event.recording)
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
      stopFallbackTimer.stop()
      if (exitCode !== 0 && !guide.stopping && guide.errorKey === "") guide.errorKey = "guide.playback"
      guide.ready = false
      guide.stopping = false
      guide.recordingActive = false
      guide.recordingStage = ""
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

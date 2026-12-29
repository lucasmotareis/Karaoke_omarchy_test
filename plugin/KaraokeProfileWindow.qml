import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Window {
  id: window

  required property QtObject strings

  property string profileName: ""
  property string langFilter: "all"
  property var profile: null
  property string errorKey: ""

  // 3-step live vocal baseline test state
  property bool testActive: false
  property bool testFinishing: false
  property string testStep: "comfort"
  property real testMicLevel: 0
  property string testLiveNote: ""
  property real testLiveMidi: -1
  property real testStableProgress: 0
  property bool testStepReady: false
  property bool testTonePlaying: false
  property real testComfortCenterMidi: -1
  property string testComfortCenterNote: ""
  property int testLowestMidi: -1
  property string testLowestNote: ""
  property int testHighestMidi: -1
  property string testHighestNote: ""
  property int testGuideMidi: 53
  property string testGuideNote: "F3"

  readonly property bool hasVocalData: profile !== null && (
    (profile.songsCount || 0) > 0 || (profile.vocalTest && profile.vocalTest.ok)
  )
  readonly property bool hasBaselineTest: profile !== null && !!(profile.vocalTest && profile.vocalTest.ok)
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-profile.py")).replace(/^file:\/\//, ""))
  readonly property string vocalTestScriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-vocal-test.py")).replace(/^file:\/\//, ""))
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(540)
  readonly property int cardHeight: Commons.Style.space(640)

  title: profileName !== "" ? strings.t("guide.profile-window-title").arg(profileName) : strings.t("guide.profile-open")
  flags: Qt.Dialog
  color: Commons.Color.popups.background
  width: cardWidth
  minimumWidth: cardWidth
  maximumWidth: cardWidth
  height: cardHeight
  minimumHeight: Commons.Style.space(460)
  maximumHeight: Commons.Style.space(780)

  onClosing: cancelVocalTest()

  function openProfile(name) {
    if (testActive) cancelVocalTest()
    profileName = name
    langFilter = "all"
    errorKey = ""
    refresh()
    show()
    raise()
    requestActivate()
  }

  function refresh() {
    if (profileName === "" || loader.running || testActive) return
    errorKey = ""
    loader.command = ["/usr/bin/python3", "-B", scriptPath, "get", "--lang", langFilter, profileName]
    loader.running = true
  }

  function resetTestState() {
    testFinishing = false
    testStep = "comfort"
    testMicLevel = 0
    testLiveNote = ""
    testLiveMidi = -1
    testStableProgress = 0
    testStepReady = false
    testTonePlaying = false
    testComfortCenterMidi = -1
    testComfortCenterNote = ""
    testLowestMidi = -1
    testLowestNote = ""
    testHighestMidi = -1
    testHighestNote = ""
    testGuideMidi = 53
    testGuideNote = "F3"
  }

  function startVocalTest() {
    if (profileName === "" || vocalTester.running) return
    errorKey = ""
    resetTestState()
    testActive = true
    vocalTester.command = ["/usr/bin/python3", "-B", vocalTestScriptPath, profileName]
    vocalTester.running = true
  }

  function sendTestCommand(payload) {
    if (vocalTester.running && !testFinishing) {
      vocalTester.write(JSON.stringify(payload) + "\n")
    }
  }

  function setTestStep(stepName) {
    testStep = stepName
    testStepReady = false
    testStableProgress = 0
    sendTestCommand({ action: "step", step: stepName })
  }

  function retryTestStep() {
    testStepReady = false
    testStableProgress = 0
    sendTestCommand({ action: "retry" })
  }

  function playGuideTone() {
    testTonePlaying = true
    toneBannerTimer.restart()
    sendTestCommand({ action: "play-tone", midi: testGuideMidi })
  }

  function nudgeAndPlayGuide(delta) {
    const nextMidi = Math.max(36, Math.min(84, testGuideMidi + delta))
    testGuideMidi = nextMidi
    testTonePlaying = true
    toneBannerTimer.restart()
    sendTestCommand({ action: "nudge-guide", delta: delta })
    sendTestCommand({ action: "play-tone", midi: nextMidi })
  }

  function finishVocalTest() {
    if (!vocalTester.running || testFinishing) return
    testFinishing = true
    vocalTester.write(JSON.stringify({ action: "finish" }) + "\n")
  }

  function cancelVocalTest() {
    toneBannerTimer.stop()
    testTonePlaying = false
    testFinishing = false
    if (vocalTester.running) {
      vocalTester.write(JSON.stringify({ action: "cancel" }) + "\n")
      stopTestTimer.restart()
    }
    testActive = false
  }

  function midiFraction(midi) {
    // Map C2 (36) .. C6 (84) into [0, 1]
    return Math.max(0, Math.min(1, (midi - 36.0) / 48.0))
  }

  function testStepTitle() {
    if (testStep === "low") return window.strings.t("guide.vocal-test-step-low")
    if (testStep === "high") return window.strings.t("guide.vocal-test-step-high")
    return window.strings.t("guide.vocal-test-step-comfort")
  }

  function testStepHint() {
    if (testStep === "low") return window.strings.t("guide.vocal-test-hint-low")
    if (testStep === "high") return window.strings.t("guide.vocal-test-hint-high")
    return window.strings.t("guide.vocal-test-hint-comfort")
  }

  function testLiveStatus() {
    if (testFinishing) return window.strings.t("guide.vocal-test-saving")
    if (testTonePlaying) return window.strings.t("guide.vocal-test-tone-playing")
    if (testStepReady) return window.strings.t("guide.vocal-test-ready")
    if (testLiveNote !== "") return window.strings.t("guide.vocal-test-holding")
    return window.strings.t("guide.vocal-test-waiting")
  }

  function canAdvanceStep() {
    if (testFinishing) return false
    if (testStep === "comfort") return testComfortCenterNote !== "" && testStepReady
    if (testStep === "low") return testLowestNote !== ""
    return testHighestNote !== ""
  }

  function advanceTestStep() {
    if (testStep === "comfort") {
      setTestStep("low")
    } else if (testStep === "low") {
      setTestStep("high")
    } else {
      finishVocalTest()
    }
  }

  function nextButtonText() {
    if (testFinishing) return window.strings.t("guide.vocal-test-saving")
    if (testStep === "comfort") return window.strings.t("guide.vocal-test-next-low")
    if (testStep === "low") return window.strings.t("guide.vocal-test-next-high")
    return window.strings.t("guide.vocal-test-finish")
  }

  function voiceTypeLabel() {
    if (!profile || !profile.voiceType) return "—"
    const vt = profile.voiceType
    const lang = String(Qt.locale().name || "").toLowerCase()
    const base = lang.startsWith("pt") ? (vt.labelPt || vt.labelEn) : (vt.labelEn || vt.labelPt)
    const confKey = vt.confidence === "high"
      ? "guide.profile-conf-high"
      : (vt.confidence === "medium"
        ? "guide.profile-conf-medium"
        : (vt.confidence === "baseline" ? "guide.profile-conf-baseline" : "guide.profile-conf-low"))
    return base + " (" + window.strings.t(confKey) + ")"
  }

  function formatRecLine(item) {
    let text = item.artist + " — " + item.title + " (" + item.range + ") · " + item.matchPct + "%"
    if (item.transposeSemitones && item.transposeSemitones !== 0) {
      const sign = item.transposeSemitones > 0 ? "+" : ""
      text += " · " + sign + item.transposeSemitones + " st"
    }
    return text
  }

  function formatHistoryLine(item) {
    const score = typeof item.score === "number" ? Math.round(item.score) + "%" : "—"
    const range = (item.lowestNote && item.highestNote) ? (item.lowestNote + "–" + item.highestNote) : ""
    return item.songTitle + " · " + score + (range ? " · " + range : "")
  }

  Timer {
    id: toneBannerTimer
    interval: 1150
    onTriggered: window.testTonePlaying = false
  }

  Timer {
    id: stopTestTimer
    interval: 1500
    onTriggered: if (vocalTester.running) vocalTester.signal(15)
  }

  Process {
    id: loader
    stdout: StdioCollector { id: profileOut }
    onExited: function(exitCode) {
      if (exitCode !== 0) {
        window.errorKey = "guide.profile-error"
        return
      }
      try {
        const data = JSON.parse(profileOut.text)
        if (data.error) {
          window.errorKey = data.error
          return
        }
        window.profile = data.profile || null
      } catch (_err) {
        window.errorKey = "guide.profile-error"
      }
    }
  }

  Process {
    id: vocalTester
    stdinEnabled: true
    stdout: SplitParser {
      onRead: function(line) {
        let ev = null
        try {
          ev = JSON.parse(line)
        } catch (_err) {
          return
        }
        if (!ev || typeof ev !== "object") return
        if (ev.type === "tick") {
          if (typeof ev.step === "string") window.testStep = ev.step
          window.testMicLevel = typeof ev.micLevel === "number" ? ev.micLevel : 0
          window.testLiveNote = ev.liveNote || ""
          window.testLiveMidi = typeof ev.liveMidi === "number" ? ev.liveMidi : -1
          window.testStableProgress = typeof ev.stableProgress === "number" ? ev.stableProgress : 0
          window.testStepReady = !!ev.stepReady
          window.testComfortCenterMidi = typeof ev.comfortCenterMidi === "number" ? ev.comfortCenterMidi : -1
          window.testComfortCenterNote = ev.comfortCenterNote || ""
          window.testLowestMidi = typeof ev.lowestMidi === "number" ? ev.lowestMidi : -1
          window.testLowestNote = ev.lowestNote || ""
          window.testHighestMidi = typeof ev.highestMidi === "number" ? ev.highestMidi : -1
          window.testHighestNote = ev.highestNote || ""
          if (typeof ev.guideMidi === "number") window.testGuideMidi = ev.guideMidi
          if (typeof ev.guideNote === "string" && ev.guideNote !== "") window.testGuideNote = ev.guideNote
        } else if (ev.type === "done") {
          stopTestTimer.stop()
          toneBannerTimer.stop()
          window.testTonePlaying = false
          window.testFinishing = false
          window.testActive = false
          if (ev.profile) window.profile = ev.profile
          if (window.langFilter !== "all") window.refresh()
        } else if (ev.type === "error") {
          stopTestTimer.stop()
          toneBannerTimer.stop()
          window.testTonePlaying = false
          window.testFinishing = false
          window.testActive = false
          window.errorKey = ev.error || "guide.vocal-test-mic-error"
        } else if (ev.type === "cancelled") {
          stopTestTimer.stop()
          window.testFinishing = false
          window.testActive = false
        }
      }
    }
    onExited: function(exitCode) {
      stopTestTimer.stop()
      if (window.testActive) {
        window.testActive = false
        window.testFinishing = false
        if (exitCode !== 0 && window.errorKey === "") {
          window.errorKey = "guide.vocal-test-mic-error"
        }
      }
    }
  }

  Shortcut {
    sequence: "Escape"
    onActivated: {
      if (window.testActive) window.cancelVocalTest()
      else window.close()
    }
  }

  component ProfileText: Text {
    textFormat: Text.PlainText
    color: Commons.Color.popups.text
    font.family: Commons.Style.font.family
    font.pixelSize: Commons.Style.font.body
  }

  ColumnLayout {
    anchors.fill: parent
    anchors.margins: window.margin
    spacing: Commons.Style.space(12)

    RowLayout {
      Layout.fillWidth: true

      ProfileText {
        Layout.fillWidth: true
        text: window.strings.t("guide.profile-window-title").arg(window.profileName || "—")
        font.pixelSize: Commons.Style.font.subtitle
        font.bold: true
      }

      Ui.Button {
        visible: !window.testActive && window.profileName !== ""
        text: window.strings.t(window.hasBaselineTest ? "guide.vocal-test-redo" : "guide.vocal-test-start")
        enabled: !loader.running && !vocalTester.running
        focusable: true
        bordered: true
        onClicked: window.startVocalTest()
      }

      Ui.Button {
        visible: !window.testActive
        text: window.strings.t("guide.refresh")
        enabled: !loader.running
        focusable: true
        bordered: true
        onClicked: window.refresh()
      }

      Ui.Button {
        text: window.strings.t("guide.close")
        focusable: true
        bordered: true
        onClicked: {
          window.cancelVocalTest()
          window.close()
        }
      }
    }

    // ---- 3-Step Guided Vocal Baseline Test ----
    ColumnLayout {
      Layout.fillWidth: true
      Layout.fillHeight: true
      visible: window.testActive
      spacing: Commons.Style.space(12)

      ProfileText {
        Layout.fillWidth: true
        text: window.testStepTitle()
        font.pixelSize: Commons.Style.font.subtitle
        font.bold: true
      }

      ProfileText {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        opacity: 0.85
        text: window.testStepHint()
      }

      Rectangle {
        Layout.fillWidth: true
        implicitHeight: liveCardCol.implicitHeight + Commons.Style.space(28)
        radius: Commons.Style.space(10)
        color: Qt.alpha(Commons.Color.popups.text, 0.05)
        border.color: Qt.alpha(Commons.Color.popups.text, 0.16)
        border.width: 1

        ColumnLayout {
          id: liveCardCol
          anchors.fill: parent
          anchors.margins: Commons.Style.space(14)
          spacing: Commons.Style.space(10)

          RowLayout {
            Layout.fillWidth: true
            spacing: Commons.Style.space(14)

            ProfileText {
              text: window.testLiveNote !== "" ? window.testLiveNote : "—"
              font.pixelSize: Commons.Style.space(32)
              font.bold: true
              Layout.minimumWidth: Commons.Style.space(76)
            }

            ColumnLayout {
              Layout.fillWidth: true
              spacing: Commons.Style.space(6)

              ProfileText {
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                font.bold: window.testStepReady
                text: window.testLiveStatus()
              }

              // Stability / capture progress bar
              Rectangle {
                Layout.fillWidth: true
                height: Commons.Style.space(6)
                radius: Commons.Style.space(3)
                color: Qt.alpha(Commons.Color.popups.text, 0.14)

                Rectangle {
                  width: parent.width * Math.max(0, Math.min(1, window.testStableProgress))
                  height: parent.height
                  radius: parent.radius
                  color: window.testStepReady ? Commons.Color.accent : Commons.Color.popups.text
                  opacity: window.testStepReady ? 1.0 : 0.75
                }
              }
            }
          }

          // Live microphone input level bar
          RowLayout {
            Layout.fillWidth: true
            spacing: Commons.Style.space(8)

            ProfileText {
              text: window.strings.t("guide.vocal-test-mic-label")
              font.pixelSize: Commons.Style.font.caption
              opacity: 0.75
            }

            Rectangle {
              Layout.fillWidth: true
              height: Commons.Style.space(6)
              radius: Commons.Style.space(3)
              color: Qt.alpha(Commons.Color.popups.text, 0.12)

              Rectangle {
                width: parent.width * Math.max(0, Math.min(1, window.testMicLevel))
                height: parent.height
                radius: parent.radius
                color: Commons.Color.accent
                opacity: 0.85
              }
            }
          }

          // Visual vocal range bar (C2 .. C6)
          ColumnLayout {
            Layout.fillWidth: true
            spacing: Commons.Style.space(4)

            Item {
              Layout.fillWidth: true
              height: Commons.Style.space(16)

              Rectangle {
                anchors.verticalCenter: parent.verticalCenter
                width: parent.width
                height: Commons.Style.space(6)
                radius: Commons.Style.space(3)
                color: Qt.alpha(Commons.Color.popups.text, 0.14)
              }

              // Captured range span highlight
              Rectangle {
                readonly property real loMidi: window.testLowestMidi > 0
                  ? window.testLowestMidi
                  : (window.testComfortCenterMidi > 0 ? window.testComfortCenterMidi : -1)
                readonly property real hiMidi: window.testHighestMidi > 0
                  ? window.testHighestMidi
                  : (window.testComfortCenterMidi > 0 ? window.testComfortCenterMidi : -1)
                visible: loMidi > 0 && hiMidi >= loMidi
                anchors.verticalCenter: parent.verticalCenter
                x: parent.width * window.midiFraction(loMidi)
                width: Math.max(Commons.Style.space(8), parent.width * (window.midiFraction(hiMidi) - window.midiFraction(loMidi)))
                height: Commons.Style.space(8)
                radius: Commons.Style.space(4)
                color: Commons.Color.accent
                opacity: 0.55
              }

              // Comfort center marker
              Rectangle {
                visible: window.testComfortCenterMidi > 0
                anchors.verticalCenter: parent.verticalCenter
                x: parent.width * window.midiFraction(window.testComfortCenterMidi) - width / 2
                width: Commons.Style.space(4)
                height: Commons.Style.space(14)
                radius: Commons.Style.space(2)
                color: Commons.Color.popups.text
              }

              // Live pitch dot
              Rectangle {
                visible: window.testLiveMidi > 0
                anchors.verticalCenter: parent.verticalCenter
                x: parent.width * window.midiFraction(window.testLiveMidi) - width / 2
                width: Commons.Style.space(12)
                height: Commons.Style.space(12)
                radius: width / 2
                color: Commons.Color.accent
                border.color: Commons.Color.popups.background
                border.width: 2
              }
            }

            RowLayout {
              Layout.fillWidth: true
              Repeater {
                model: ["C2", "C3", "C4", "C5", "C6"]
                ProfileText {
                  required property string modelData
                  required property int index
                  Layout.fillWidth: index < 4
                  text: modelData
                  font.pixelSize: Commons.Style.font.caption
                  opacity: 0.6
                }
              }
            }
          }

          ProfileText {
            Layout.fillWidth: true
            font.pixelSize: Commons.Style.font.bodySmall
            opacity: 0.85
            text: window.strings.t("guide.vocal-test-summary")
                    .arg(window.testComfortCenterNote || "—")
                    .arg(window.testLowestNote || "—")
                    .arg(window.testHighestNote || "—")
          }
        }
      }

      // Optional synthesized reference note (Steps 2 & 3)
      RowLayout {
        Layout.fillWidth: true
        visible: window.testStep === "low" || window.testStep === "high"
        spacing: Commons.Style.space(6)

        ProfileText {
          text: window.strings.t("guide.vocal-test-guide-label")
          font.pixelSize: Commons.Style.font.bodySmall
          opacity: 0.8
        }

        Ui.Button {
          text: "−"
          enabled: !window.testFinishing && window.testGuideMidi > 36
          focusable: true
          bordered: true
          onClicked: window.nudgeAndPlayGuide(-1)
        }

        Ui.Button {
          text: window.strings.t("guide.vocal-test-play-guide").arg(window.testGuideNote)
          enabled: !window.testFinishing
          focusable: true
          bordered: true
          onClicked: window.playGuideTone()
        }

        Ui.Button {
          text: "+"
          enabled: !window.testFinishing && window.testGuideMidi < 84
          focusable: true
          bordered: true
          onClicked: window.nudgeAndPlayGuide(1)
        }

        Item { Layout.fillWidth: true }
      }

      Item { Layout.fillHeight: true }

      RowLayout {
        Layout.fillWidth: true
        spacing: Commons.Style.space(8)

        Ui.Button {
          text: window.strings.t("guide.vocal-test-retry")
          enabled: !window.testFinishing
          focusable: true
          bordered: true
          onClicked: window.retryTestStep()
        }

        Item { Layout.fillWidth: true }

        Ui.Button {
          text: window.strings.t("guide.prepare-cancel")
          enabled: !window.testFinishing
          focusable: true
          bordered: true
          onClicked: window.cancelVocalTest()
        }

        Ui.Button {
          text: window.nextButtonText()
          enabled: window.canAdvanceStep()
          selected: window.canAdvanceStep()
          focusable: true
          bordered: true
          onClicked: window.advanceTestStep()
        }
      }
    }

    // ---- Standard Vocal Profile View ----
    ScrollView {
      Layout.fillWidth: true
      Layout.fillHeight: true
      visible: !window.testActive
      clip: true
      ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

      ColumnLayout {
        width: parent.width
        spacing: Commons.Style.space(12)

        ProfileText {
          Layout.fillWidth: true
          visible: loader.running
          text: window.strings.t("guide.profile-loading")
        }

        ColumnLayout {
          Layout.fillWidth: true
          visible: !loader.running && window.profile !== null && !window.hasVocalData
          spacing: Commons.Style.space(10)

          ProfileText {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            opacity: 0.82
            text: window.strings.t("guide.profile-empty")
          }

          Ui.Button {
            text: window.strings.t("guide.vocal-test-start-cta")
            selected: true
            bordered: true
            focusable: true
            onClicked: window.startVocalTest()
          }
        }

        ColumnLayout {
          Layout.fillWidth: true
          visible: !loader.running && window.hasVocalData
          spacing: Commons.Style.space(10)

          ProfileText {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            font.bold: true
            text: window.strings.t("guide.profile-type-line").arg(window.voiceTypeLabel())
          }

          ProfileText {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: window.strings.t("guide.profile-range-line")
                    .arg(window.profile ? window.profile.lowestNote : "—")
                    .arg(window.profile ? window.profile.highestNote : "—")
                    .arg(window.profile ? (window.profile.comfortLowNote + "–" + window.profile.comfortHighNote) : "—")
                    .arg(window.profile ? window.profile.medianNote : "—")
          }

          ProfileText {
            Layout.fillWidth: true
            visible: window.profile !== null && (window.profile.songsCount || 0) > 0
            wrapMode: Text.WordWrap
            font.pixelSize: Commons.Style.font.bodySmall
            opacity: 0.8
            text: window.strings.t("guide.profile-stats-line")
                    .arg(window.profile ? (window.profile.songsCount || 0) : 0)
                    .arg(window.profile && typeof window.profile.averageScore === "number"
                         ? Math.round(window.profile.averageScore) + "%"
                         : "—")
          }

          ProfileText {
            Layout.fillWidth: true
            visible: window.profile !== null && (window.profile.songsCount || 0) === 0 && window.hasBaselineTest
            wrapMode: Text.WordWrap
            font.pixelSize: Commons.Style.font.bodySmall
            opacity: 0.8
            text: window.strings.t("guide.profile-baseline-stats")
                    .arg(window.profile && window.profile.vocalTest ? (window.profile.vocalTest.createdAt || "") : "")
          }

          // AI feedback written by Antigravity via karaoke-coach MCP
          ColumnLayout {
            Layout.fillWidth: true
            visible: window.profile !== null && !!window.profile.aiFeedback
            spacing: Commons.Style.space(5)

            ProfileText {
              Layout.fillWidth: true
              text: window.strings.t("guide.profile-ai-title")
              font.bold: true
            }

            ProfileText {
              Layout.fillWidth: true
              wrapMode: Text.WordWrap
              text: window.profile && window.profile.aiFeedback ? (window.profile.aiFeedback.summary || "") : ""
            }

            ProfileText {
              Layout.fillWidth: true
              visible: !!(window.profile && window.profile.aiFeedback && window.profile.aiFeedback.voiceTypeNote)
              wrapMode: Text.WordWrap
              font.pixelSize: Commons.Style.font.bodySmall
              opacity: 0.85
              text: window.profile && window.profile.aiFeedback ? (window.profile.aiFeedback.voiceTypeNote || "") : ""
            }

            Repeater {
              model: window.profile && window.profile.aiFeedback ? (window.profile.aiFeedback.tips || []) : []
              ProfileText {
                required property string modelData
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                font.pixelSize: Commons.Style.font.bodySmall
                opacity: 0.85
                text: "• " + modelData
              }
            }
          }

          ProfileText {
            Layout.fillWidth: true
            visible: window.profile !== null && !window.profile.aiFeedback
            wrapMode: Text.WordWrap
            font.pixelSize: Commons.Style.font.bodySmall
            opacity: 0.72
            text: window.strings.t("guide.profile-ai-hint").arg(window.profileName)
          }

          RowLayout {
            Layout.fillWidth: true

            ProfileText {
              Layout.fillWidth: true
              text: window.strings.t("guide.profile-recs-title")
              font.bold: true
            }

            Ui.ButtonGroup {
              options: [
                { value: "all", label: window.strings.t("guide.profile-lang-all") },
                { value: "pt", label: "PT" },
                { value: "en", label: "EN" }
              ]
              value: window.langFilter
              enabled: !loader.running
              onChanged: function(value) {
                if (value === window.langFilter) return
                window.langFilter = value
                window.refresh()
              }
            }
          }

          Repeater {
            model: window.profile ? (window.profile.offlineRecommendations || []).slice(0, 10) : []
            ProfileText {
              required property var modelData
              Layout.fillWidth: true
              wrapMode: Text.WordWrap
              font.pixelSize: Commons.Style.font.bodySmall
              text: "• " + window.formatRecLine(modelData)
            }
          }

          ProfileText {
            Layout.fillWidth: true
            visible: window.profile !== null && (window.profile.history || []).length > 0
            text: window.strings.t("guide.profile-history-title")
            font.bold: true
          }

          Repeater {
            model: window.profile ? (window.profile.history || []).slice(0, 10) : []
            ProfileText {
              required property var modelData
              Layout.fillWidth: true
              wrapMode: Text.WordWrap
              font.pixelSize: Commons.Style.font.bodySmall
              opacity: 0.85
              text: "• " + window.formatHistoryLine(modelData)
            }
          }
        }

        ProfileText {
          Layout.fillWidth: true
          visible: window.errorKey !== ""
          wrapMode: Text.WordWrap
          text: visible ? window.strings.t(window.errorKey) : ""
        }
      }
    }
  }
}

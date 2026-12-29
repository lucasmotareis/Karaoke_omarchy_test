import QtQuick
import QtQuick.Dialogs
import QtQuick.Layouts
import qs.Commons as Commons
import qs.Ui as Ui

Window {
  id: window

  required property QtObject controller
  required property QtObject strings
  property bool choosingVocal: false
  property bool addingProfile: false
  property string newProfileName: ""
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(480)
  readonly property int cardHeight: Math.ceil(contents.implicitHeight + margin * 2)

  title: strings.t("guide.title")
  flags: Qt.Dialog
  color: Commons.Color.popups.background
  width: cardWidth
  minimumWidth: cardWidth
  maximumWidth: cardWidth
  height: cardHeight
  minimumHeight: cardHeight
  maximumHeight: cardHeight
  onClosing: {
    preparation.close()
    recordingReview.close()
    profileView.close()
  }

  Connections {
    target: window.controller
    function onRecordingReady(sessionPath) {
      recordingReview.openSession(sessionPath, window.controller.activeProfile)
    }
  }

  function chooseTrack(vocal) {
    choosingVocal = vocal
    if (vocal && window.controller.guidesFolder !== "")
      picker.currentFolder = "file://" + window.controller.guidesFolder
    picker.open()
  }

  function formatTime(seconds) {
    if (seconds < 0) return "—"
    const wholeSeconds = Math.floor(Math.max(0, seconds))
    return Math.floor(wholeSeconds / 60) + ":" + String(wholeSeconds % 60).padStart(2, "0")
  }

  function submitNewProfile() {
    const trimmed = newProfileName.trim()
    if (trimmed === "") return
    window.controller.createProfile(trimmed)
    newProfileName = ""
    addingProfile = false
  }

  FileDialog {
    id: picker
    title: window.strings.t(window.choosingVocal ? "guide.vocal" : "guide.instrumental")
    fileMode: FileDialog.OpenFile
    nameFilters: window.choosingVocal ? [
      window.strings.t("guide.audio-files") + " (*.mp3 *.wav *.ogg *.opus *.flac *.m4a *.aac *.aif *.aiff)",
      window.strings.t("guide.all-files") + " (*)"
    ] : [
      window.strings.t("guide.prepare-media-files") + " (*.mp4 *.webm *.mkv *.mov *.mp3 *.flac *.wav *.m4a *.ogg *.opus *.aac)",
      window.strings.t("guide.all-files") + " (*)"
    ]
    onAccepted: {
      const path = decodeURIComponent(String(selectedFile).replace(/^file:\/\//, ""))
      if (window.choosingVocal) window.controller.useVocalFile(path)
      else {
        window.controller.instrumental = path
        window.controller.backingLink = ""
        window.controller.clearSyncStatus()
      }
      window.controller.errorKey = ""
    }
  }

  KaraokeGuidePrepareWindow {
    id: preparation
    strings: window.strings
    canUse: !window.controller.busy
    onGuideSelected: function(path) {
      window.controller.useVocalFile(path)
      window.requestActivate()
    }
  }

  KaraokeRecordingWindow {
    id: recordingReview
    strings: window.strings
    onSessionDiscarded: {
      if (window.controller.lastRecordingSession === recordingReview.sessionPath)
        window.controller.lastRecordingSession = ""
    }
    onProfileUpdated: function(name) {
      window.controller.refreshProfiles()
    }
    onOpenProfileRequested: function(name) {
      if (name !== "") profileView.openProfile(name)
    }
  }

  KaraokeProfileWindow {
    id: profileView
    strings: window.strings
  }

  Shortcut {
    sequence: "Escape"
    enabled: !picker.visible
    onActivated: window.close()
  }

  component GuideText: Text {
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
    spacing: Commons.Style.space(12)

    RowLayout {
      Layout.fillWidth: true

      GuideText {
        Layout.fillWidth: true
        text: window.strings.t("guide.title")
        font.pixelSize: Commons.Style.font.subtitle
        font.bold: true
      }

      Ui.Button {
        text: window.strings.t("guide.prepare-title")
        focusable: true
        bordered: true
        onClicked: {
          preparation.show()
          preparation.requestActivate()
        }
      }

      Ui.Button {
        text: window.strings.t("guide.close")
        focusable: true
        bordered: true
        onClicked: window.close()
      }
    }

    RowLayout {
      Layout.fillWidth: true
      enabled: !window.controller.busy

      Ui.Dropdown {
        Layout.fillWidth: true
        label: window.strings.t("guide.profile-label")
        options: window.controller.profiles
        value: window.controller.activeProfile
        enabled: options.length > 0
        onChanged: function(value) { window.controller.selectProfile(value) }
      }

      Ui.Button {
        text: window.strings.t(window.addingProfile ? "guide.prepare-cancel" : "guide.profile-new")
        focusable: true
        bordered: true
        onClicked: {
          window.addingProfile = !window.addingProfile
          window.newProfileName = ""
        }
      }

      Ui.Button {
        text: window.strings.t("guide.profile-open")
        enabled: window.controller.activeProfile !== ""
        focusable: true
        bordered: true
        onClicked: profileView.openProfile(window.controller.activeProfile)
      }
    }

    RowLayout {
      Layout.fillWidth: true
      visible: window.addingProfile

      Ui.TextField {
        Layout.fillWidth: true
        placeholderText: window.strings.t("guide.profile-name-placeholder")
        maximumLength: 40
        text: window.newProfileName
        onTextEdited: window.newProfileName = text
        onAccepted: window.submitNewProfile()
      }

      Ui.Button {
        text: window.strings.t("guide.profile-create")
        enabled: window.newProfileName.trim() !== ""
        focusable: true
        bordered: true
        selected: true
        onClicked: window.submitNewProfile()
      }
    }

    KaraokeYouTubeFields {
      Layout.fillWidth: true
      controller: window.controller
      strings: window.strings
      onChooseBacking: window.chooseTrack(false)
      onChooseVocal: window.chooseTrack(true)
    }

    RowLayout {
      Layout.fillWidth: true
      enabled: !window.controller.busy

      Ui.Dropdown {
        Layout.fillWidth: true
        label: window.strings.t("guide.headphones")
        options: window.controller.outputs
        value: window.controller.headset
        enabled: options.length > 0 && !window.controller.discovering
        onChanged: function(value) { window.controller.headset = value }
      }

      Ui.Button {
        text: window.strings.t("guide.refresh")
        focusable: true
        bordered: true
        enabled: !window.controller.discovering
        onClicked: window.controller.refreshOutputs()
      }
    }

    GuideText {
      Layout.fillWidth: true
      visible: !window.controller.discovering && window.controller.outputs.length === 0
      wrapMode: Text.WordWrap
      text: window.strings.t("guide.connect-headphones")
    }

    RowLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(14)

      Ui.NumberField {
        enabled: !window.controller.syncing
        label: window.strings.t("guide.delay")
        fieldWidth: Commons.Style.space(106)
        from: -1000
        to: 1000
        stepSize: 25
        value: window.controller.delay
        onModified: function(value) { window.controller.setUserDelay(value) }
      }

      Item { Layout.fillWidth: true }

      Ui.Button {
        text: window.strings.t(window.controller.recordEnabled ? "guide.record-toggle-on" : "guide.record-toggle-off")
        selected: window.controller.recordEnabled
        enabled: !window.controller.busy
        focusable: true
        bordered: true
        onClicked: window.controller.recordEnabled = !window.controller.recordEnabled
      }
    }

    GuideText {
      Layout.fillWidth: true
      wrapMode: Text.WordWrap
      font.pixelSize: Commons.Style.font.bodySmall
      opacity: 0.75
      text: window.strings.t("guide.youtube-delay")
    }

    GuideText {
      Layout.fillWidth: true
      visible: window.controller.ready
      wrapMode: Text.WordWrap
      text: window.controller.webBacking < 0 || window.controller.webOriginal < 0
            ? window.strings.t("guide.youtube-wait")
            : window.strings.t("guide.youtube-clocks")
                .arg(window.formatTime(window.controller.webBacking))
                .arg(window.formatTime(window.controller.webOriginal))
    }

    GuideText {
      Layout.fillWidth: true
      visible: window.controller.recordingActive || window.controller.recordingStage !== ""
      wrapMode: Text.WordWrap
      font.bold: true
      text: window.controller.recordingStage !== ""
            ? window.strings.t(window.controller.recordingStage)
            : window.strings.t("guide.record-live").arg(window.formatTime(window.controller.recordingSeconds))
    }

    RowLayout {
      Layout.fillWidth: true

      Ui.Button {
        visible: !window.controller.syncing
        text: window.strings.t(window.controller.ready
                              ? (window.controller.paused ? "guide.resume" : "guide.pause")
                              : "guide.youtube-open")
        focusable: true
        bordered: true
        enabled: window.controller.canPlay || (window.controller.ready && !window.controller.stopping &&
                 window.controller.webBacking >= 0 && window.controller.webOriginal >= 0)
        onClicked: {
          if (window.controller.ready) window.controller.controlPlayback("pause")
          else window.controller.start()
        }
      }

      Ui.Button {
        visible: !window.controller.active && !window.controller.syncing
        enabled: window.controller.canSync
        text: window.strings.t("guide.auto-sync")
        focusable: true
        bordered: true
        onClicked: window.controller.autoSync(false)
      }

      Ui.Button {
        visible: !window.controller.active && !window.controller.syncing &&
                 window.controller.lastRecordingSession !== ""
        text: window.strings.t("guide.record-last")
        focusable: true
        bordered: true
        onClicked: recordingReview.openSession(window.controller.lastRecordingSession, window.controller.activeProfile)
      }

      Ui.Button {
        visible: window.controller.syncing
        enabled: !window.controller.syncCancelling
        text: window.strings.t("guide.prepare-cancel")
        focusable: true
        bordered: true
        onClicked: window.controller.cancelSync()
      }

      Ui.Button {
        visible: window.controller.ready
        enabled: window.controller.webCanSync && !window.controller.stopping
        text: window.strings.t("guide.youtube-sync")
        focusable: true
        bordered: true
        onClicked: window.controller.syncYouTube("youtube-sync")
      }

      Ui.Button {
        visible: window.controller.ready
        enabled: window.controller.webCanSync && !window.controller.stopping
        text: window.strings.t("guide.youtube-go-cue")
        focusable: true
        bordered: true
        onClicked: window.controller.syncYouTube("youtube-cue")
      }

      Ui.Button {
        visible: window.controller.active
        text: window.strings.t("guide.stop")
        focusable: true
        bordered: true
        enabled: !window.controller.stopping
        onClicked: window.controller.stop()
      }

      GuideText {
        Layout.fillWidth: true
        visible: window.controller.syncing || (window.controller.active && !window.controller.ready)
        wrapMode: Text.WordWrap
        text: window.controller.syncing
              ? window.strings.t(window.controller.syncCancelling ? "guide.prepare-cancelling" : window.controller.syncStage)
              : window.strings.t("guide.youtube-opening")
      }
    }

    GuideText {
      Layout.fillWidth: true
      visible: !window.controller.active && !window.controller.syncing && window.controller.syncNotice !== ""
      wrapMode: Text.WordWrap
      text: !visible ? ""
            : (window.controller.syncNotice === "guide.sync-aligned"
               ? window.strings.t(window.controller.syncNotice)
               : window.strings.t(window.controller.syncNotice).arg(Commons.I18n.formatNumber(Math.abs(window.controller.syncOffset), 2)))
    }

    GuideText {
      Layout.fillWidth: true
      visible: window.controller.ready && window.controller.webNotice !== ""
      wrapMode: Text.WordWrap
      text: visible ? window.strings.t(window.controller.webNotice) : ""
    }

    GuideText {
      Layout.fillWidth: true
      visible: window.controller.errorKey !== ""
      wrapMode: Text.WordWrap
      text: visible ? window.strings.t(window.controller.errorKey) : ""
    }
  }
}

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
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(450)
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
  onClosing: preparation.close()

  function chooseTrack(vocal) {
    choosingVocal = vocal
    picker.open()
  }

  function formatTime(seconds) {
    if (seconds < 0) return "—"
    const wholeSeconds = Math.floor(Math.max(0, seconds))
    return Math.floor(wholeSeconds / 60) + ":" + String(wholeSeconds % 60).padStart(2, "0")
  }

  FileDialog {
    id: picker
    title: window.strings.t(window.choosingVocal ? "guide.vocal" : "guide.instrumental")
    fileMode: FileDialog.OpenFile
    nameFilters: window.choosingVocal || !window.controller.youtubeMode ? [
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
        if (window.controller.youtubeMode) window.controller.backingLink = ""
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

  component TrackPicker: RowLayout {
    id: trackRow
    required property string label
    required property string path
    required property string cue
    readonly property real cueWidth: Commons.Style.space(98)
    signal browse()
    signal cueEdited(string text)

    ColumnLayout {
      Layout.fillWidth: true
      spacing: Commons.Style.space(3)

      GuideText {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        text: trackRow.label
        font.bold: true
      }

      GuideText {
        Layout.fillWidth: true
        elide: Text.ElideMiddle
        text: trackRow.path.split("/").pop() || window.strings.t("guide.unselected")
        opacity: 0.75
      }
    }

    Ui.Button {
      text: window.strings.t("guide.choose")
      focusable: true
      bordered: true
      onClicked: trackRow.browse()
    }

    ColumnLayout {
      Layout.minimumWidth: trackRow.cueWidth
      Layout.maximumWidth: trackRow.cueWidth
      spacing: Commons.Style.space(3)

      GuideText {
        text: window.strings.t("guide.youtube-point")
        font.pixelSize: Commons.Style.font.bodySmall
      }

      Ui.TextField {
        Layout.fillWidth: true
        text: trackRow.cue
        maximumLength: 20
        placeholderText: "0:00"
        onTextEdited: trackRow.cueEdited(text)
      }
    }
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
        text: window.strings.t("guide.close")
        focusable: true
        bordered: true
        onClicked: window.close()
      }
    }

    RowLayout {
      Layout.fillWidth: true

      Ui.ButtonGroup {
        options: [
          { value: "files", label: window.strings.t("guide.source-files") },
          { value: "youtube", label: "YouTube" }
        ]
        value: window.controller.sourceMode
        enabled: !window.controller.busy
        onChanged: function(value) {
          window.controller.sourceMode = value
          window.controller.errorKey = ""
          window.controller.clearSyncStatus()
        }
      }

      Item { Layout.fillWidth: true }

      Ui.Button {
        text: window.strings.t("guide.prepare-title")
        focusable: true
        bordered: true
        onClicked: {
          preparation.show()
          preparation.requestActivate()
        }
      }
    }

    TrackPicker {
      Layout.fillWidth: true
      visible: !window.controller.youtubeMode
      label: window.strings.t("guide.instrumental")
      path: window.controller.instrumental
      cue: window.controller.localBackingCue
      enabled: !window.controller.busy
      onBrowse: window.chooseTrack(false)
      onCueEdited: function(text) {
        window.controller.localBackingCue = text
        window.controller.cuesAutoFilled = false
      }
    }

    TrackPicker {
      Layout.fillWidth: true
      visible: !window.controller.youtubeMode
      label: window.strings.t("guide.vocal")
      path: window.controller.vocal
      cue: window.controller.localVocalCue
      enabled: !window.controller.busy
      onBrowse: window.chooseTrack(true)
      onCueEdited: function(text) {
        window.controller.localVocalCue = text
        window.controller.cuesAutoFilled = false
      }
    }

    GuideText {
      Layout.fillWidth: true
      visible: !window.controller.youtubeMode
      wrapMode: Text.WordWrap
      font.pixelSize: Commons.Style.font.bodySmall
      opacity: 0.75
      text: window.strings.t("guide.same-version")
    }

    KaraokeYouTubeFields {
      Layout.fillWidth: true
      visible: window.controller.youtubeMode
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
      spacing: Commons.Style.space(28)

      Ui.NumberField {
        visible: !window.controller.youtubeMode
        enabled: !window.controller.busy
        label: window.strings.t("guide.volume")
        value: window.controller.volume
        stepSize: 5
        onModified: function(value) { window.controller.volume = value }
      }

      Ui.NumberField {
        enabled: !window.controller.syncing && (!window.controller.active || window.controller.youtubeMode)
        label: window.strings.t("guide.delay")
        fieldWidth: Commons.Style.space(106)
        from: -1000
        to: 1000
        stepSize: 25
        value: window.controller.delay
        onModified: function(value) { window.controller.setUserDelay(value) }
      }
    }

    GuideText {
      Layout.fillWidth: true
      wrapMode: Text.WordWrap
      font.pixelSize: Commons.Style.font.bodySmall
      opacity: 0.75
      text: window.strings.t(window.controller.youtubeMode ? "guide.youtube-delay" : "guide.delay-help")
    }

    RowLayout {
      Layout.fillWidth: true
      visible: window.controller.ready && !window.controller.youtubeMode
      enabled: !window.controller.stopping && window.controller.duration > 0

      GuideText { text: window.formatTime(window.controller.position) }

      Ui.PanelSlider {
        Layout.fillWidth: true
        Layout.preferredHeight: implicitHeight
        minimum: 0
        maximum: Math.max(1, window.controller.duration)
        value: window.controller.position
        onReleased: function(position) { window.controller.controlPlayback("seek", position) }
      }

      GuideText { text: window.formatTime(window.controller.duration) }
    }

    GuideText {
      Layout.fillWidth: true
      visible: window.controller.ready && window.controller.youtubeMode
      wrapMode: Text.WordWrap
      text: window.controller.webBacking < 0 || window.controller.webOriginal < 0
            ? window.strings.t("guide.youtube-wait")
            : window.strings.t("guide.youtube-clocks")
                .arg(window.formatTime(window.controller.webBacking))
                .arg(window.formatTime(window.controller.webOriginal))
    }

    RowLayout {
      Layout.fillWidth: true

      Ui.Button {
        visible: !window.controller.syncing
        text: window.strings.t(window.controller.ready
                              ? (window.controller.paused ? "guide.resume" : "guide.pause")
                              : (window.controller.youtubeMode ? "guide.youtube-open" : "guide.play"))
        focusable: true
        bordered: true
        enabled: window.controller.canPlay || (window.controller.ready && !window.controller.stopping &&
                 (!window.controller.youtubeMode ||
                  (window.controller.webBacking >= 0 && window.controller.webOriginal >= 0)))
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
        visible: window.controller.syncing
        enabled: !window.controller.syncCancelling
        text: window.strings.t("guide.prepare-cancel")
        focusable: true
        bordered: true
        onClicked: window.controller.cancelSync()
      }

      Ui.Button {
        visible: window.controller.ready && window.controller.youtubeMode
        enabled: window.controller.webCanSync && !window.controller.stopping
        text: window.strings.t("guide.youtube-sync")
        focusable: true
        bordered: true
        onClicked: window.controller.syncYouTube("youtube-sync")
      }

      Ui.Button {
        visible: window.controller.ready && window.controller.youtubeMode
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
              : window.strings.t(window.controller.youtubeMode ? "guide.youtube-opening" : "guide.preparing")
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
      visible: window.controller.ready && window.controller.youtubeMode &&
               window.controller.webNotice !== ""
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

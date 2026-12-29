import QtQuick
import QtQuick.Dialogs
import QtQuick.Layouts
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Window {
  id: window

  required property QtObject strings
  required property bool canUse
  signal guideSelected(string path)

  property string sourceMode: "url"
  property string link: ""
  property string file: ""
  property string result: ""
  property string stage: ""
  property string errorKey: ""
  property bool cancelling: false

  readonly property bool canPrepare: !worker.running && (sourceMode === "url" ? link.trim() !== "" : file !== "")
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-prepare.py")).replace(/^file:\/\//, ""))
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(450)
  readonly property int cardHeight: Math.ceil(contents.implicitHeight + margin * 2)

  title: strings.t("guide.prepare-title")
  flags: Qt.Dialog
  color: Commons.Color.popups.background
  width: cardWidth
  minimumWidth: cardWidth
  maximumWidth: cardWidth
  height: cardHeight
  minimumHeight: cardHeight
  maximumHeight: cardHeight

  onClosing: cancel()

  function resetResult() {
    result = ""
    errorKey = ""
  }

  function start() {
    if (!canPrepare) return
    resetResult()
    cancelling = false
    const fromLink = sourceMode === "url"
    stage = fromLink ? "guide.prepare-downloading" : "guide.prepare-extracting"
    worker.command = [
      "/usr/bin/python3", "-B", scriptPath, fromLink ? "--url" : "--file",
      fromLink ? link.trim() : file
    ]
    worker.running = true
  }

  function cancel() {
    if (!worker.running || cancelling) return
    cancelling = true
    worker.signal(15)
  }

  Process {
    id: worker
    onStarted: if (window.cancelling) signal(15)
    stdout: SplitParser {
      onRead: function(line) {
        const event = JSON.parse(line)
        if (event.stage) window.stage = event.stage
        if (event.result) window.result = event.result
        if (event.error) window.errorKey = event.error
      }
    }
    onExited: function(exitCode) {
      if (!window.cancelling && window.result === "" && window.errorKey === "")
        window.errorKey = "guide.prepare-error"
      window.cancelling = false
    }
  }

  FileDialog {
    id: picker
    title: window.strings.t("guide.prepare-source-file")
    fileMode: FileDialog.OpenFile
    nameFilters: [
      window.strings.t("guide.prepare-media-files") + " (*.mp4 *.webm *.mkv *.mov *.mp3 *.flac *.wav *.m4a *.ogg *.opus *.aac)",
      window.strings.t("guide.all-files") + " (*)"
    ]
    onAccepted: {
      window.file = decodeURIComponent(String(selectedFile).replace(/^file:\/\//, ""))
      window.resetResult()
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
        text: window.strings.t("guide.prepare-title")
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

    Ui.ButtonGroup {
      options: [
        { value: "url", label: window.strings.t("guide.prepare-source-url") },
        { value: "file", label: window.strings.t("guide.prepare-source-file") }
      ]
      enabled: !worker.running
      value: window.sourceMode
      onChanged: function(value) {
        if (value === window.sourceMode) return
        window.sourceMode = value
        window.resetResult()
      }
    }

    ColumnLayout {
      Layout.fillWidth: true
      visible: window.sourceMode === "url"
      spacing: Commons.Style.space(5)
      Ui.TextField {
        Layout.fillWidth: true
        placeholderText: "https://…"
        maximumLength: 8192
        text: window.link
        readOnly: worker.running
        onTextEdited: {
          window.link = text
          window.resetResult()
        }
      }
      GuideText {
        Layout.fillWidth: true
        wrapMode: Text.WordWrap
        font.pixelSize: Commons.Style.font.bodySmall
        opacity: 0.8
        text: window.strings.t("guide.prepare-link-hint")
      }
    }

    RowLayout {
      Layout.fillWidth: true
      visible: window.sourceMode === "file"
      GuideText {
        Layout.fillWidth: true
        elide: Text.ElideMiddle
        text: window.file.split("/").pop() || window.strings.t("guide.unselected")
      }
      Ui.Button {
        text: window.strings.t("guide.choose")
        enabled: !worker.running
        focusable: true
        bordered: true
        onClicked: picker.open()
      }
    }

    GuideText {
      Layout.fillWidth: true
      visible: worker.running || window.errorKey !== ""
      wrapMode: Text.WordWrap
      text: window.strings.t(worker.running
                            ? (window.cancelling ? "guide.prepare-cancelling" : window.stage)
                            : window.errorKey)
    }

    GuideText {
      Layout.fillWidth: true
      visible: !worker.running && window.result !== ""
      elide: Text.ElideMiddle
      text: window.result.split("/").pop()
    }

    RowLayout {
      Ui.Button {
        visible: !worker.running
        text: window.strings.t("guide.prepare-isolate")
        enabled: window.canPrepare
        focusable: true
        bordered: true
        onClicked: window.start()
      }
      Ui.Button {
        visible: worker.running
        text: window.strings.t("guide.prepare-cancel")
        enabled: !window.cancelling
        focusable: true
        bordered: true
        onClicked: window.cancel()
      }
      Ui.Button {
        visible: !worker.running && window.result !== ""
        text: window.strings.t("guide.prepare-use")
        enabled: window.canUse
        focusable: true
        bordered: true
        selected: true
        onClicked: {
          window.close()
          window.guideSelected(window.result)
        }
      }
    }
  }
}

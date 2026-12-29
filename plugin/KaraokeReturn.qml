import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons as Commons
import qs.Ui as Ui

Scope {
  id: microphoneReturn

  property string route: "hdmi"
  property bool panelOpen: false
  property color foreground: Commons.Color.foreground
  property string fontFamily: Commons.Style.font.family
  property bool loopbackActive: false
  property string requestedAction: "status"
  property string errorKey: ""
  readonly property string labelKey: (route === "hdmi" ? "" : route + "-") + (loopbackActive ? "on" : "off")
  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-hdmi.py")).replace(/^file:\/\//, ""))

  onPanelOpenChanged: if (panelOpen) request("status")

  function request(action) {
    if (commandProcess.running) return
    requestedAction = action
    errorKey = ""
    commandProcess.running = true
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  Process {
    id: commandProcess
    command: ["/usr/bin/python3", "-B", microphoneReturn.scriptPath, microphoneReturn.requestedAction, "--route", microphoneReturn.route]
    stdout: StdioCollector { id: response }

    onExited: function(exitCode) {
      const result = response.text.trim()
      if (exitCode === 0 && (result === "on" || result === "off")) {
        microphoneReturn.loopbackActive = result === "on"
      } else if (["no-hdmi", "no-line", "no-fifine", "no-mic", "mic-muted"].includes(result)) {
        microphoneReturn.errorKey = result
      } else {
        microphoneReturn.errorKey = "audio-error"
      }
    }
  }

  property Component control: Component {
    Column {
      spacing: Commons.Style.space(4)

      Ui.Button {
        objectName: "karaoke-" + microphoneReturn.route
        width: parent.width
        fontFamily: microphoneReturn.fontFamily
        foreground: microphoneReturn.foreground
        text: strings.t(commandProcess.running ? "working" : microphoneReturn.labelKey)
        enabled: !commandProcess.running
        selected: microphoneReturn.loopbackActive
        bordered: true
        leftAlign: true
        focusable: true
        onClicked: microphoneReturn.request("toggle")
      }

      Text {
        width: parent.width
        visible: microphoneReturn.errorKey !== ""
        text: visible ? strings.t(microphoneReturn.errorKey) : ""
        textFormat: Text.PlainText
        font.family: microphoneReturn.fontFamily
        font.pixelSize: Commons.Style.font.caption
        color: microphoneReturn.foreground
        wrapMode: Text.WordWrap
      }
    }
  }
}

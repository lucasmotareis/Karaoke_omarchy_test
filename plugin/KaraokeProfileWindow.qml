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

  readonly property string scriptPath: decodeURIComponent(
    String(Qt.resolvedUrl("karaoke-profile.py")).replace(/^file:\/\//, ""))
  readonly property real margin: Commons.Style.space(20)
  readonly property int cardWidth: Commons.Style.space(520)
  readonly property int cardHeight: Commons.Style.space(620)

  title: profileName !== "" ? strings.t("guide.profile-window-title").arg(profileName) : strings.t("guide.profile-open")
  flags: Qt.Dialog
  color: Commons.Color.popups.background
  width: cardWidth
  minimumWidth: cardWidth
  maximumWidth: cardWidth
  height: cardHeight
  minimumHeight: Commons.Style.space(440)
  maximumHeight: Commons.Style.space(760)

  function openProfile(name) {
    profileName = name
    langFilter = "all"
    errorKey = ""
    refresh()
    show()
    raise()
    requestActivate()
  }

  function refresh() {
    if (profileName === "" || loader.running) return
    errorKey = ""
    loader.command = ["/usr/bin/python3", "-B", scriptPath, "get", "--lang", langFilter, profileName]
    loader.running = true
  }

  function voiceTypeLabel() {
    if (!profile || !profile.voiceType) return "—"
    const vt = profile.voiceType
    const lang = String(Qt.locale().name || "").toLowerCase()
    const base = lang.startsWith("pt") ? (vt.labelPt || vt.labelEn) : (vt.labelEn || vt.labelPt)
    const confKey = vt.confidence === "high"
      ? "guide.profile-conf-high"
      : (vt.confidence === "medium" ? "guide.profile-conf-medium" : "guide.profile-conf-low")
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

  Shortcut {
    sequence: "Escape"
    onActivated: window.close()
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
        onClicked: window.close()
      }
    }

    ScrollView {
      Layout.fillWidth: true
      Layout.fillHeight: true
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

        ProfileText {
          Layout.fillWidth: true
          visible: !loader.running && window.profile !== null && (window.profile.songsCount || 0) === 0
          wrapMode: Text.WordWrap
          opacity: 0.8
          text: window.strings.t("guide.profile-empty")
        }

        ColumnLayout {
          Layout.fillWidth: true
          visible: !loader.running && window.profile !== null && (window.profile.songsCount || 0) > 0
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
            wrapMode: Text.WordWrap
            font.pixelSize: Commons.Style.font.bodySmall
            opacity: 0.8
            text: window.strings.t("guide.profile-stats-line")
                    .arg(window.profile ? (window.profile.songsCount || 0) : 0)
                    .arg(window.profile && typeof window.profile.averageScore === "number"
                         ? Math.round(window.profile.averageScore) + "%"
                         : "—")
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

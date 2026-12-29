import QtQuick
import QtQuick.Layouts
import qs.Commons as Commons
import qs.Ui as Ui

ColumnLayout {
  id: fields

  required property QtObject controller
  required property QtObject strings
  signal chooseBacking()
  signal chooseVocal()

  spacing: Commons.Style.space(11)

  component Label: Text {
    textFormat: Text.PlainText
    color: Commons.Color.popups.text
    font.family: Commons.Style.font.family
    font.pixelSize: Commons.Style.font.body
  }

  component VideoField: ColumnLayout {
    id: video
    required property string label
    required property string link
    required property string cue
    property string filename: ""
    property bool allowsFile: false
    signal linkEdited(string text)
    signal cueEdited(string text)
    signal browse()

    Layout.fillWidth: true
    spacing: Commons.Style.space(4)

    RowLayout {
      Layout.fillWidth: true
      Label {
        Layout.fillWidth: true
        text: video.label
        font.bold: true
      }
      Label {
        Layout.preferredWidth: Commons.Style.space(98)
        text: fields.strings.t("guide.youtube-point")
        font.pixelSize: Commons.Style.font.bodySmall
      }
    }

    RowLayout {
      Layout.fillWidth: true
      Ui.TextField {
        Layout.fillWidth: true
        text: video.link
        maximumLength: 2048
        placeholderText: video.filename || fields.strings.t("guide.youtube-link")
        readOnly: fields.controller.busy
        onTextEdited: video.linkEdited(text)
      }
      Ui.Button {
        visible: video.allowsFile
        enabled: !fields.controller.busy
        text: fields.strings.t("guide.youtube-file")
        focusable: true
        bordered: true
        onClicked: video.browse()
      }
      Ui.TextField {
        Layout.preferredWidth: Commons.Style.space(98)
        text: video.cue
        maximumLength: 20
        placeholderText: "0:00"
        readOnly: fields.controller.syncing
        onTextEdited: video.cueEdited(text)
      }
    }
  }

  VideoField {
    label: fields.strings.t("guide.youtube-backing")
    link: fields.controller.backingLink
    cue: fields.controller.backingCue
    allowsFile: true
    filename: fields.controller.instrumental.split("/").pop()
    onLinkEdited: function(text) {
      fields.controller.backingLink = text
      fields.controller.clearSyncStatus()
    }
    onCueEdited: function(text) {
      fields.controller.backingCue = text
      fields.controller.cuesAutoFilled = false
    }
    onBrowse: fields.chooseBacking()
  }

  VideoField {
    label: fields.strings.t(fields.controller.youtubeGuideFile ? "guide.vocal" : "guide.youtube-original")
    link: fields.controller.youtubeGuideFile ? "" : fields.controller.originalLink
    cue: fields.controller.originalCue
    allowsFile: true
    filename: fields.controller.youtubeGuideFile ? fields.controller.vocal.split("/").pop() : ""
    onLinkEdited: function(text) {
      fields.controller.originalLink = text
      fields.controller.youtubeGuideFile = false
      fields.controller.clearSyncStatus()
    }
    onCueEdited: function(text) {
      fields.controller.originalCue = text
      fields.controller.cuesAutoFilled = false
    }
    onBrowse: fields.chooseVocal()
  }

  Label {
    Layout.fillWidth: true
    wrapMode: Text.WordWrap
    font.pixelSize: Commons.Style.font.bodySmall
    opacity: 0.75
    text: fields.strings.t("guide.youtube-reference")
  }
}

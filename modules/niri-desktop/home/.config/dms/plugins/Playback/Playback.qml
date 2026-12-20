import QtQuick
import Quickshell.Services.Mpris
import qs.Common
import qs.Services
import qs.DCommon.Widgets
import qs.Widgets
import qs.Modules.Plugins

PluginComponent {
    id: root
    layerNamespacePlugin: "playback"
    readonly property MprisPlayer player: MprisController.activePlayer
    readonly property bool available: !!player && !MprisController.isFirefoxYoutubeHoverPreview(player)
    readonly property bool playing: player?.playbackState === MprisPlaybackState.Playing
    readonly property real duration: MprisController.activePlayerStableLength
    readonly property bool timed: !!player?.positionSupported && duration > 0
    onAvailableChanged: setVisibilityOverride(available)
    Component.onCompleted: setVisibilityOverride(available)

    component Control: Item {
        required property string symbol
        required property string hint
        signal triggered()
        width: 25
        height: root.widgetThickness
        Accessible.role: Accessible.Button
        Accessible.name: hint
        Accessible.onPressAction: triggered()
        DIcon {
            anchors.centerIn: parent
            name: parent.symbol
            size: 16
            color: Theme.widgetTextColor
        }
        StateLayer {
            stateColor: Theme.widgetTextColor
            cornerRadius: Theme.cornerRadiusFull
            tooltipText: parent.hint
            onClicked: parent.triggered()
        }
    }

    horizontalBarPill: Component {
        Row {
            Control {
                visible: !!root.player?.canGoPrevious
                symbol: "skip_previous"
                hint: "Previous"
                onTriggered: MprisController.previous()
            }
            Control {
                width: 36
                enabled: !!root.player?.canTogglePlaying
                symbol: root.playing ? "pause" : "play_arrow"
                hint: root.playing ? "Pause" : "Play"
                onTriggered: MprisController.playPause()

                Loader {
                    anchors.centerIn: parent
                    active: root.surfaceLive && root.available
                    sourceComponent: DCircularWavyProgress {
                        width: 31
                        height: 31
                        color: Theme.primary
                        trackColor: Theme.withAlpha(Theme.primary, 0.32)
                        strokeWidth: 1.8
                        trackStrokeWidth: 1.4
                        wavelength: 12
                        maxWaveAmplitude: SettingsData.reduceMotion ? 0 : 1.5
                        waveSpeed: root.playing && !SettingsData.reduceMotion ? 13 : 0
                        progress: root.timed ? root.player.position / root.duration : 1
                        amplitudeFunction: p => root.playing ? 1 : 0
                        Component.onCompleted: MprisController.addPositionRef()
                        Component.onDestruction: MprisController.removePositionRef()
                    }
                }
            }
            Control {
                visible: !!root.player?.canGoNext
                symbol: "skip_next"
                hint: "Next"
                onTriggered: MprisController.next()
            }
        }
    }
}

//@ pragma UseQApplication
import Quickshell
import Quickshell.Wayland
import QtQuick

ShellRoot {
    PanelWindow {
        visible: Windows.inOverview
        anchors { top: true; left: true; right: true; bottom: true }
        color: "#54090a19"
        exclusionMode: ExclusionMode.Ignore
        WlrLayershell.layer: WlrLayer.Background
        WlrLayershell.namespace: "overview-dim"
        mask: Region {}
    }

    // Keep the desktop clock behind windows and out of the overview.
    PanelWindow {
        visible: !Windows.active && !Windows.inOverview
        anchors.top: true
        margins.top: Math.round(screen.height * 0.19)
        implicitWidth: clock.implicitWidth + 8
        implicitHeight: clock.implicitHeight + 8
        color: "transparent"
        exclusionMode: ExclusionMode.Ignore
        WlrLayershell.layer: WlrLayer.Bottom
        WlrLayershell.namespace: "idle-clock"
        mask: Region {}
        SystemClock { id: time; precision: SystemClock.Minutes }
        Text {
            id: clock
            anchors.centerIn: parent
            text: Qt.formatTime(time.date, Theme.settings.clockFormat === "12h" ? "hh:mm AP" : "hh:mm").split(" ")[0]
            color: "#e4d5fb"
            font.family: Theme.font
            font.weight: Font.ExtraLight
            font.pixelSize: Math.round(Math.min(172, Screen.height * 0.15))
            font.letterSpacing: -4
        }
    }

    // One Dock per chosen screen, recreated when the screen comes back: a
    // monitor that powers off disconnects its output, and a layer surface
    // bound to the vanished output never maps again on its own.
    Variants {
        model: {
            const want = Items.behavior.output;
            const named = Quickshell.screens.filter(s => want && s.name === want);
            if (named.length) return named;
            return Quickshell.screens.length ? [Quickshell.screens[0]] : [];
        }
        Dock {
            required property var modelData
            screen: modelData
        }
    }
}

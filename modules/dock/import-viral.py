"""Copy selected PNGs from a local Viral 17.1.0 APK. Never install or run the Android app."""

import argparse
import hashlib
import os
from pathlib import Path
from zipfile import ZipFile

# Verified with Android apksig. Keep both the file names and digest versioned together.
APK_SHA256 = "eb66b36e172f6e434c4677a8a7977bb56ef3839ab9e067b28f961325a485bf40"
ICONS = {
    "Zen": "system_browser_note_ux",
    "Steam": "app_steam",
    "Discord": "app_discord",
    "YouTube Music": "google_youtube_music_fancy",
    "Launchers": "system_appdrawer_folder_game",
    "Battle.net": "app_battle_net",
    "Bitwarden": "app_bitwarden",
    "Games": "system_appdrawer_folder_gaming",
    "Misc": "system_appdrawer_folder_star",
    "Anime": "app_anime_boxes",
    "Krita": "app_krita",
    "StabilityMatrix": "system_gallery_ai",
    "Start With Tavern": "system_zzz_local_bar",
    "FilmCraft": "system_video_editor",
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    args = parser.parse_args()
    data_dir = Path(os.getenv("DOCK_DATA_DIR") or Path.home() / ".local/share/dock")
    output = data_dir / "viral"
    with args.apk.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != APK_SHA256:
            parser.error("Expected the verified Viral 17.1.0 base APK")
        output.mkdir(parents=True, exist_ok=True)
        with ZipFile(source) as archive:
            for label, drawable in ICONS.items():
                image = archive.read(f"res/drawable-nodpi-v4/{drawable}.png")
                (output / f"{label}.png").write_bytes(image)


if __name__ == "__main__":
    main()

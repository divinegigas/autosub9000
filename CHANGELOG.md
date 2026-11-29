# Changelog

## 1.2.1
- First published release. Same features as 1.2.0 (the 1.2.0 release build failed on
  GitHub's build servers).

## 1.2.0
- **Replace the original files** option for media libraries. Same name and folder, so
  `.nfo` files and artwork keep matching. The new file is checked before the original is
  touched, originals go to the Trash, and each file keeps its format (AVI/WebM become
  MKV). The file date is preserved, and re-runs replace earlier AutoSub tracks instead
  of duplicating them.
- Existing text subtitle tracks are now kept in MP4/MOV files.
- Sidecar subtitles are named `<name>.<lang>.srt` so Kodi, Jellyfin and Plex find them.
- Checks for free disk space before writing the new video.

## 1.1.0
- **Check for updates** in the new ⋯ options menu (also `--check-update` / `--update`).
  It only goes online when you click it. Updates are verified by SHA-256 and replace the
  AppImage in place, so menu entries keep working.
- About dialog and a shortcut to the models folder.

## 1.0.1
- Fixed long videos getting stuck repeating the same subtitle line for the rest of the
  file. Each 30-second window is now decoded independently, and any remaining runs of
  repeated lines are detected and re-transcribed automatically.

## 1.0.0
- First release.

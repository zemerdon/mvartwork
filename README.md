# MVArtwork

**Optional native artwork cache for Media Vision.**

MVArtwork stores library posters independently of Core and Media Vision API. It is installed and managed through the Media Vision API administration interface and has its own version, cache, backups and rollback. Core and API remain usable without it.

[Latest Stable release](https://github.com/zemerdon/mvartwork/releases/latest) · [Media Vision Core](https://github.com/zemerdon/media-vision-native) · [Media Vision API](https://github.com/zemerdon/media-vision-api-native)

## Features

- Separate Series, Season and Movie registrations and cache entries.
- Library-scoped poster synchronization, progress, cancellation and manual artwork selection.
- Portable artwork backup and guarded import.
- Explicit stale-artwork review and cleanup, with freshness and mass-deletion safeguards.
- No media-file deletion or IMDb index rebuild as part of artwork cleanup.

Use the independent Media Vision API WebUI on a trusted management network to configure this optional component. Its cache is not a replacement for your media library or metadata database.

Stable is the only supported public release channel. Consult the version-specific release notes for changes and compatibility.


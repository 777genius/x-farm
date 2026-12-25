"""Firefox preferences that save traffic without changing what a page can see.

Images, requests, prefetch and preconnect are left alone: a page can tell when they
are blocked. See docs/TRAFFIC.md.
"""

# Requests Firefox sends to Mozilla on its own. No page can read these settings.
_BACKGROUND_PREFS = {
    "browser.search.update": False,
    "browser.discovery.enabled": False,
    "extensions.systemAddon.update.enabled": False,
}
# 1 is Firefox's own default (audible autoplay blocked), 5 blocks muted video too.
_AUTOPLAY_PREF = "media.autoplay.default"
_AUTOPLAY_VALUES = {"default": 1, "block": 5}


def traffic_prefs(config=None):
    """Preferences for `browser_settings.traffic_saver`; a profile's own ones win over them.

    `enabled` (true) turns off background downloads. `video_autoplay` is not touched
    unless set: "block" saves video traffic but a page can read it; "default" puts
    Firefox's value back, which a saved profile needs after "block".
    """
    config = config or {}
    prefs = dict(_BACKGROUND_PREFS) if config.get("enabled", True) else {}
    autoplay = config.get("video_autoplay")
    if autoplay is not None:
        if autoplay not in _AUTOPLAY_VALUES:
            raise ValueError('traffic_saver.video_autoplay must be "default" or "block".')
        prefs[_AUTOPLAY_PREF] = _AUTOPLAY_VALUES[autoplay]
    return prefs

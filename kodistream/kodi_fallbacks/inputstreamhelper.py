"""Minimal fallback for `script.module.inputstreamhelper`."""


class Helper:
    def __init__(self, protocol: str, drm: str | None = None) -> None:
        self.protocol = protocol
        self.drm = drm

    def check_inputstream(self) -> bool:
        # Returning False keeps standard direct URLs (e.g. .m3u8|headers) untouched
        return False

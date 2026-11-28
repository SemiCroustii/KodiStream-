"""Minimal `kodi_six` compatibility shim for Python 3 Kodi plugins."""

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

__all__ = ["xbmc", "xbmcaddon", "xbmcgui", "xbmcplugin", "xbmcvfs"]

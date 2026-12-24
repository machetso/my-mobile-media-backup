"""Messenger folders (user request 2026-12-24): where the common messengers keep the photos and
videos on the phone – only pictures and videos, never voice messages, documents, stickers or
backups. No Qt here.

Paths are inside the phone's shared storage. Android 11+ apps keep their media under
Android/media/<package>; older versions used a folder at the top. Signal, Threema, Telegram and
Facebook Messenger keep their files private – only the photos/videos saved to the gallery land in
Pictures/<App> and Movies/<App>.
"""

_WA = "Android/media/com.whatsapp/WhatsApp/Media/"
_WAB = "Android/media/com.whatsapp.w4b/WhatsApp Business/Media/"
_TG = "Android/media/org.telegram.messenger/Telegram/"

MESSENGERS = {
    "WhatsApp": [_WA + "WhatsApp Images", _WA + "WhatsApp Video", _WA + "WhatsApp Animated Gifs",
                 "WhatsApp/Media/WhatsApp Images", "WhatsApp/Media/WhatsApp Video",
                 "WhatsApp/Media/WhatsApp Animated Gifs"],
    "WhatsApp Business": [_WAB + "WhatsApp Business Images", _WAB + "WhatsApp Business Video",
                          _WAB + "WhatsApp Business Animated Gifs"],
    "Signal": ["Pictures/Signal", "Movies/Signal"],
    "Threema": ["Pictures/Threema", "Movies/Threema", "Threema/Threema Pictures", "Threema/Threema Videos"],
    "Telegram": ["Pictures/Telegram", "Movies/Telegram", _TG + "Telegram Images", _TG + "Telegram Video",
                 "Telegram/Telegram Images", "Telegram/Telegram Video"],
    "Facebook Messenger": ["Pictures/Messenger", "Movies/Messenger"],
}


def all_folders():
    return [f for fs in MESSENGERS.values() for f in fs]


def is_messenger_folder(folder):
    return folder.strip("/") in all_folders()


def found_on(src):
    """The messenger folders that exist on the connected phone (one small check each)."""
    out = []
    for f in all_folders():
        try:
            if src.folder_exists(f):
                out.append(f)
        except Exception:  # noqa: BLE001 - only an offer
            pass
    return out


def app_of(folder):
    for name, fs in MESSENGERS.items():
        if folder.strip("/") in fs:
            return name
    return ""

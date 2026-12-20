"""The version of an Android app file (.apk): versionName and versionCode from its
AndroidManifest.xml (Android's binary XML). No Qt, no Android tools.

Why (user bug report 2026-12-20): the program assumed the phone app it carries has the program's
own version. After the program became 0.9.9.4 while the carried app was still 0.9.9.3, every
"update" installed 0.9.9.3 again and the update was offered again and again. Now the program reads
the version from the app file itself.
"""

import struct
import zipfile

_RES_STRING_POOL, _RES_XML, _RES_XML_RESOURCE_MAP, _RES_XML_START_ELEMENT = 0x0001, 0x0003, 0x0180, 0x0102
_UTF8 = 0x100
_TYPE_STRING, _TYPE_INT_DEC, _TYPE_INT_HEX = 0x03, 0x10, 0x11
_ATTR_VERSION_CODE, _ATTR_VERSION_NAME = 0x0101021B, 0x0101021C      # android:versionCode / versionName


def _strings(data, start):
    _t, hsize, _size, count, _styles, flags, strings_start, _ss = struct.unpack_from("<HHIIIIII", data, start)
    offsets = struct.unpack_from(f"<{count}I", data, start + hsize)
    base = start + strings_start
    out = []
    for off in offsets:
        p = base + off
        if flags & _UTF8:
            n = data[p]                                   # length in UTF-16 units (skipped)
            p += 2 if n & 0x80 else 1
            n = data[p]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | data[p + 1]
                p += 2
            else:
                p += 1
            out.append(data[p:p + n].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", data, p)[0]
            p += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
                p += 2
            out.append(data[p:p + 2 * n].decode("utf-16-le", "replace"))
    return out


def manifest_version(data):
    """(versionName, versionCode) from a binary AndroidManifest.xml; None if not found."""
    t, hsize, size = struct.unpack_from("<HHI", data, 0)
    if t != _RES_XML:
        return None
    strings, resmap = [], []
    pos = hsize
    while pos + 8 <= min(size, len(data)):
        ctype, chsize, csize = struct.unpack_from("<HHI", data, pos)
        if csize < 8:
            return None
        if ctype == _RES_STRING_POOL:
            strings = _strings(data, pos)
        elif ctype == _RES_XML_RESOURCE_MAP:
            resmap = list(struct.unpack_from(f"<{(csize - chsize) // 4}I", data, pos + chsize))
        elif ctype == _RES_XML_START_ELEMENT:
            _ns, name, astart, asize, acount = struct.unpack_from("<iiHHH", data, pos + 16)
            if 0 <= name < len(strings) and strings[name] == "manifest":
                vname = vcode = None
                for i in range(acount):
                    a = pos + 16 + astart + i * asize
                    _ans, aname, raw, _vs, _r, vtype, vdata = struct.unpack_from("<iiiHBBI", data, a)
                    rid = resmap[aname] if 0 <= aname < len(resmap) else None
                    label = strings[aname] if 0 <= aname < len(strings) else ""
                    if rid == _ATTR_VERSION_NAME or label == "versionName":
                        idx = raw if raw >= 0 else (vdata if vtype == _TYPE_STRING else -1)
                        vname = strings[idx] if 0 <= idx < len(strings) else None
                    elif rid == _ATTR_VERSION_CODE or label == "versionCode":
                        if vtype in (_TYPE_INT_DEC, _TYPE_INT_HEX):
                            vcode = vdata
                        elif 0 <= raw < len(strings) and strings[raw].isdigit():
                            vcode = int(strings[raw])
                return vname, vcode
        pos += csize
    return None


def apk_version(path):
    """(versionName, versionCode) of an .apk file; None if it cannot be read."""
    try:
        with zipfile.ZipFile(path) as z:
            return manifest_version(z.read("AndroidManifest.xml"))
    except (OSError, KeyError, zipfile.BadZipFile, struct.error, IndexError, ValueError):
        return None

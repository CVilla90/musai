"""Small PDF files for tests, written by hand so the suite needs no PDF-making library."""

import base64

#: One page, asks for a password to open.
LOCKED = base64.b64decode(
    "JVBERi0xLjcKJcK1wrYKJSBXcml0dGVuIGJ5IE11UERGIDEuMjguMgoKMSAwIG9iago8PC9UeXBlL0NhdGFsb2cvUGFnZXMgMiAw"
    "IFIvSW5mbzw8L1Byb2R1Y2VyPEJBMzk5ODc4NDFCNUZDMkIzQ0RFNkY3MEU1RjQzQTUyRjgxNEYyNDU3RkQ3QUU2MEFEMjE4M0I0"
    "M0FEQzlDMkY+Pj4+PgplbmRvYmoKCjIgMCBvYmoKPDwvVHlwZS9QYWdlcy9Db3VudCAxL0tpZHNbNCAwIFJdPj4KZW5kb2JqCgoz"
    "IDAgb2JqCjw8L0ZvbnQ8PC9oZWx2IDUgMCBSPj4+PgplbmRvYmoKCjQgMCBvYmoKPDwvVHlwZS9QYWdlL01lZGlhQm94WzAgMCAy"
    "MDAgMTAwXS9Sb3RhdGUgMC9SZXNvdXJjZXMgMyAwIFIvUGFyZW50IDIgMCBSL0NvbnRlbnRzWzYgMCBSXT4+CmVuZG9iagoKNSAw"
    "IG9iago8PC9UeXBlL0ZvbnQvU3VidHlwZS9UeXBlMS9CYXNlRm9udC9IZWx2ZXRpY2EvRW5jb2RpbmcvV2luQW5zaUVuY29kaW5n"
    "Pj4KZW5kb2JqCgo2IDAgb2JqCjw8L0xlbmd0aCA5Ni9GaWx0ZXIvRmxhdGVEZWNvZGU+PgpzdHJlYW0KUOpiWZhC4jyrE4qzryx0"
    "a0gLx/7fM5n0RZ3/h23IbjH+ChmbpGHLscOyz1Chc9dLWxFQmHWL6nbfOjJpvpZvbAzDNiOgH7cWdCMjosu30WQWIhQ9hDSmSxiH"
    "0wAGqY6ACmVuZHN0cmVhbQplbmRvYmoKCnhyZWYKMCA3CjAwMDAwMDAwMDAgNjU1MzUgZiAKMDAwMDAwMDA0MiAwMDAwMCBuIAow"
    "MDAwMDAwMTcyIDAwMDAwIG4gCjAwMDAwMDAyMjQgMDAwMDAgbiAKMDAwMDAwMDI2NSAwMDAwMCBuIAowMDAwMDAwMzcyIDAwMDAw"
    "IG4gCjAwMDAwMDA0NjEgMDAwMDAgbiAKCnRyYWlsZXIKPDwvU2l6ZSA3L1Jvb3QgMSAwIFIvSURbPDIzMDg3Q0MzQTQ1RTMyNzND"
    "MkJBQzJBMDZCNjk3RkMzPjw5OUE4OUE0ODNGRDk5MzY5ODAxNURDRjg4MEI5QTRGQT5dL0VuY3J5cHQ8PC9GaWx0ZXIvU3RhbmRh"
    "cmQvUiA2L1YgNS9MZW5ndGggMjU2L1AgLTQvRW5jcnlwdE1ldGFkYXRhIHRydWUvU3RtRi9TdGRDRi9TdHJGL1N0ZENGL0NGPDwv"
    "U3RkQ0Y8PC9BdXRoRXZlbnQvRG9jT3Blbi9DRk0vQUVTVjMvTGVuZ3RoIDMyPj4+Pi9PPEE4NDVEQTlFODE2OUVFMUY0QkE5ODM4"
    "MTc3OTVDNjBDOUI2ODIxNEQ2MzU4MTYzQzdERkQ0OUFFQUU1RUEzMkEyMzJFNTlFMzQyMTNDRDMxQUI4Q0RBOTlERDQ2OTlDMj4v"
    "VTxFMkIyRDcwMUMwRDkxNzdFRjAwQTI2RTA3MTQ5NzE5REIwRUQwMzEyRUU3NUUyNDY3MzI2RUUzQTNEMERDODc2N0ZGNkJEM0Q3"
    "ODZEQjE2MzAwNzM4NERERDAzMEU2Rjk+L09FPDMyRUQ4RTRBNjU1MjhBNjZDMThFNzdFMzU1OUYwQzFCQ0IxMkE4MTc3ODlFOTU2"
    "RUI0NzlERDkxQ0Y0ODEzMUI+L1VFPDk3NURFRjI1RDlGRTVFMTY4QTE4REJFMDUxMkRCODJEOTMzOUUwNjBFOTFBRTk4MzA2OEQ4"
    "QUQ3RkVEODBFMzA+L1Blcm1zPEM3RkM2MTNEMjVGMzFDRUNERjAzN0IxMzM1MjYwNTQyPj4+Pj4Kc3RhcnR4cmVmCjYyNQolJUVP"
    "Rgo=")


def make_pdf(*pages, width=612, height=792) -> bytes:
    """One page per text ("" for an empty page); "\\n" starts a new line."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"]
    kids = []
    for text in pages:
        shown = b" T* ".join(
            b"(" + line.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") + b") Tj"
            for line in text.split("\n")) if text else b""
        stream = b"BT /F1 12 Tf 16 TL 72 %d Td " % (height - 72) + shown + b" ET" if text else b""
        kids.append(len(objects) + 1)
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 3 0 R >> >> >>" % (width, height, len(objects) + 2))
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(kids), b" ".join(b"%d 0 R" % kid for kid in kids))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(out)

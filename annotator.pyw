"""Screenshot Annotator (Windows) - Feishu / Lark style screenshot tool

Capture:
  * Ctrl+Shift+A   freeze the screen, hover a window to auto-select it (or drag any area),
                   then resize / move the selection with the handles.
  * Win+Shift+S    still works: the Windows snip opens in the same editor.

Tools:  Box, Oval, Arrow, Line, Pen, Marker, Text, Text box, Mosaic (box), Mosaic (brush),
        Number markers, Undo / Redo, Pin to screen, Screenshot to OCR (text select),
        Long screenshot (auto scroll + stitch), Screen recording (area + pause), Save as..., Copy.
Phone:  plug in an Android phone with USB (USB debugging on) and its screen opens on the PC
        (live, with mouse / keyboard control). Uses scrcpy, which the app can download for you.

Needs:  Python 3.9+  and  Pillow   (pip install pillow)
Record: also needs  pip install opencv-python numpy   (only for screen recording)
OCR:    uses the text recognition built into Windows 10/11 (nothing extra to install).
        Falls back to Tesseract (pip install pytesseract + the Tesseract program).
Run:    double-click annotator.pyw   (or:  pythonw annotator.pyw)
"""
import ctypes
import io
import math
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

try:
    import tkinter as tk
    from PIL import ImageGrab, ImageTk
except Exception:  # lets the drawing code be tested without a display
    tk = None

HOTKEY_LABEL = "Ctrl+Shift+A"
SAVE_DIR = os.path.join(os.path.expanduser("~"), "Pictures", "Annotated Screenshots")
COLORS = ["#ff5252", "#ff9100", "#ffeb3b", "#00c853", "#40c4ff", "#2979ff", "#000000", "#ffffff"]
UI_FONT = "Segoe UI"
ACCENT = "#2979ff"
TOOLS_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
                         "ScreenshotAnnotator", "scrcpy")
VIDEO_DIR = os.path.join(os.path.expanduser("~"), "Videos", "Screen Recordings")

# shared between the background thread and the Tk thread
STATE = {"armed_until": 0.0, "ignore_seq": -1}


# --------------------------------------------------------------------------
# Drawing helpers (pure Pillow, so what you see is exactly what gets copied)
# --------------------------------------------------------------------------
def rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def lum(h):
    r, g, b = rgb(h)
    return 0.299 * r + 0.587 * g + 0.114 * b


def contrast(h):
    """Black or white, whichever is easier to read on color h."""
    return (0, 0, 0) if lum(h) > 140 else (255, 255, 255)


_font_cache = {}


def load_font(px):
    if px in _font_cache:
        return _font_cache[px]
    font = None
    for name in ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(name, px)
            break
        except Exception:
            pass
    if font is None:
        font = ImageFont.load_default()
    _font_cache[px] = font
    return font


def wrap_text(text, font, max_w):
    lines = []
    for para in text.split("\n"):
        line = ""
        for word in para.split(" "):
            test = word if not line else line + " " + word
            if line and font.getlength(test) > max_w:
                lines.append(line)
                line = word
            else:
                line = test
        lines.append(line)
    return lines


def put_text(draw, x, y, text, fs, color, halo, max_w=None):
    """halo=True adds a contrasting outline so the text stays readable on any background."""
    font = load_font(fs)
    lines = wrap_text(text, font, max_w) if max_w else text.split("\n")
    kw = {}
    if halo:
        outline = (0, 0, 0) if sum(color) / 3 > 140 else (255, 255, 255)
        kw = dict(stroke_width=max(2, fs // 9), stroke_fill=outline + (255,))
    for i, line in enumerate(lines):
        draw.text((x, y + i * fs * 1.25), line, font=font, fill=color + (255,), **kw)


def apply_mosaic(img, a):
    """Pixelate part of img (a box or a brush stroke), in place."""
    blk = max(6, a["lw"] * 3)
    W, H = img.size
    brush = a["type"] == "mosaicb"
    if brush:
        pts = a["pts"]
        w = a["lw"] * 5
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        bb = (min(xs) - w, min(ys) - w, max(xs) + w, max(ys) + w)
    else:
        x0, y0, x1, y1 = a["box"]
        bb = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    bx0 = max(0, int(bb[0]) // blk * blk)
    by0 = max(0, int(bb[1]) // blk * blk)
    bx1, by1 = min(W, int(bb[2]) + 1), min(H, int(bb[3]) + 1)
    if bx1 - bx0 < 2 or by1 - by0 < 2:
        return
    region = img.crop((bx0, by0, bx1, by1)).convert("RGB")
    rw, rh = region.size
    small = region.resize((max(1, -(-rw // blk)), max(1, -(-rh // blk))), Image.BOX)
    pix = small.resize((small.width * blk, small.height * blk), Image.NEAREST).crop((0, 0, rw, rh))
    mask = Image.new("L", (rw, rh), 0)
    md = ImageDraw.Draw(mask)
    if brush:
        r = w / 2
        local = [(x - bx0, y - by0) for x, y in pts]
        if len(local) == 1:
            x, y = local[0]
            md.ellipse([x - r, y - r, x + r, y + r], fill=255)
        for (x0, y0), (x1, y1) in zip(local, local[1:]):
            md.line([x0, y0, x1, y1], fill=255, width=int(w))
            md.ellipse([x1 - r, y1 - r, x1 + r, y1 + r], fill=255)
    else:
        md.rectangle((bb[0] - bx0, bb[1] - by0, bb[2] - bx0, bb[3] - by0), fill=255)
    img.paste(pix.convert("RGBA"), (bx0, by0), mask)


def draw_ann(img, a):
    """Draw one annotation dict onto an RGBA image."""
    t = a["type"]
    col = rgb(a["color"])
    lw = a["lw"]

    if t in ("mosaic", "mosaicb"):
        apply_mosaic(img, a)
        return

    if t == "num":
        d = ImageDraw.Draw(img)
        x, y = a["x"], a["y"]
        r = max(12, int(a["fs"] * 0.6))
        d.ellipse([x - r, y - r, x + r, y + r], fill=col + (255,), outline=(255, 255, 255, 255), width=2)
        d.text((x, y), str(a["n"]), font=load_font(max(10, int(r * 1.1))),
               fill=contrast(a["color"]) + (255,), anchor="mm")
        return

    if t in ("pen", "marker"):
        pts = a["pts"]
        if t == "marker":
            layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
            d = ImageDraw.Draw(layer)
            fill = col + (110,)
            w = lw * 4
        else:
            layer = None
            d = ImageDraw.Draw(img)
            fill = col + (255,)
            w = lw
        r = w / 2
        if len(pts) == 1:
            x, y = pts[0]
            d.ellipse([x - r, y - r, x + r, y + r], fill=fill)
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            d.line([x0, y0, x1, y1], fill=fill, width=int(w))
            d.ellipse([x1 - r, y1 - r, x1 + r, y1 + r], fill=fill)
        if layer is not None:
            img.alpha_composite(layer)
        return

    if t in ("rect", "ellipse", "tbox"):
        x0, y0, x1, y1 = a["box"]
        bx = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
        if bx[2] - bx[0] < 2 or bx[3] - bx[1] < 2:
            return
        if a.get("fill"):
            alpha = 240 if t == "tbox" else 90   # text boxes get a solid fill so text is clear
            layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
            ld = ImageDraw.Draw(layer)
            (ld.ellipse if t == "ellipse" else ld.rectangle)(bx, fill=col + (alpha,))
            img.alpha_composite(layer)
        d = ImageDraw.Draw(img)
        (d.ellipse if t == "ellipse" else d.rectangle)(bx, outline=col + (255,), width=lw)
        if t == "tbox" and a.get("text"):
            max_w = bx[2] - bx[0] - 12
            if a.get("fill"):
                put_text(d, bx[0] + 6, bx[1] + 6, a["text"], a["fs"], contrast(a["color"]), False, max_w)
            else:
                put_text(d, bx[0] + 6, bx[1] + 6, a["text"], a["fs"], col, True, max_w)
        return

    if t in ("line", "arrow"):
        x0, y0, x1, y1 = a["box"]
        if abs(x1 - x0) + abs(y1 - y0) < 2:
            return
        d = ImageDraw.Draw(img)
        d.line([x0, y0, x1, y1], fill=col + (255,), width=lw)
        d.ellipse([x0 - lw / 2, y0 - lw / 2, x0 + lw / 2, y0 + lw / 2], fill=col + (255,))
        if t == "arrow":
            ang = math.atan2(y1 - y0, x1 - x0)
            hl = 12 + lw * 3
            p1 = (x1 - hl * math.cos(ang - 0.45), y1 - hl * math.sin(ang - 0.45))
            p2 = (x1 - hl * math.cos(ang + 0.45), y1 - hl * math.sin(ang + 0.45))
            d.polygon([(x1, y1), p1, p2], fill=col + (255,))
        return

    if t == "text":
        d = ImageDraw.Draw(img)
        x, y, fs = a["x"], a["y"], a["fs"]
        if a.get("fill"):
            font = load_font(fs)
            lines = a["text"].split("\n")
            wmax = max(font.getlength(s) for s in lines)
            d.rectangle([x - 2, y - 2, x + wmax + 10, y + len(lines) * fs * 1.25 + 6], fill=col + (255,))
            put_text(d, x + 4, y + 3, a["text"], fs, contrast(a["color"]), False)
        else:
            put_text(d, x + 4, y + 3, a["text"], fs, col, True)


def safe_draw(img, a):
    try:
        draw_ann(img, a)
    except Exception:
        pass


# --------------------------------------------------------------------------
# OCR (screenshot -> text)
# --------------------------------------------------------------------------
# Uses the OCR engine that ships with Windows 10/11 through PowerShell, so there
# is nothing extra to install. Every recognised WORD comes back with its position
# on the screenshot, so the editor can let you select words and highlight them.
# It reads in the languages installed in Windows
# (Settings > Time & language > Language & region).
OCR_PS_SCRIPT = r'''
param([string]$InPath, [string]$OutPath)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType = WindowsRuntime]

$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
    $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $task.Wait(-1)
    $task.Result
}

$file    = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($InPath)) ([Windows.Storage.StorageFile])
$stream  = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap  = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine  = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($engine -eq $null) { throw 'No OCR language is installed in Windows.' }
$result  = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

$inv = [System.Globalization.CultureInfo]::InvariantCulture
function F($v) { ([double]$v).ToString('0.##', $inv) }
$rows = New-Object System.Collections.Generic.List[string]
$li = 0
foreach ($line in $result.Lines) {
    foreach ($w in $line.Words) {
        $r = $w.BoundingRect
        $t = $w.Text -replace "[\t\r\n]", ' '
        $rows.Add(("{0}`t{1}`t{2}`t{3}`t{4}`t{5}" -f $li, (F $r.X), (F $r.Y), (F $r.Width), (F $r.Height), $t))
    }
    $li++
}
[System.IO.File]::WriteAllText($OutPath, ($rows -join "`n"), (New-Object System.Text.UTF8Encoding($false)))
'''


def _ocr_scale(img):
    """Small snips read better enlarged; Windows OCR rejects images over ~2600 px."""
    m = max(img.size)
    if m < 1000:
        return 2.0
    if m > 2400:
        return 2400.0 / m
    return 1.0


def _prepare_for_ocr(img, scale):
    im = img.convert("RGB")
    if scale != 1.0:
        im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    return im


def ocr_windows(img):
    """OCR with the engine built into Windows 10/11.
    Returns a list of words: {"text", "line", "box": (x0, y0, x1, y1)} in screenshot pixels."""
    scale = _ocr_scale(img)
    tmpdir = tempfile.mkdtemp(prefix="annot_ocr_")
    try:
        in_png = os.path.join(tmpdir, "in.png")
        out_txt = os.path.join(tmpdir, "out.txt")
        ps1 = os.path.join(tmpdir, "ocr.ps1")
        _prepare_for_ocr(img, scale).save(in_png)
        with open(ps1, "w", encoding="utf-8-sig") as f:
            f.write(OCR_PS_SCRIPT)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1,
             "-InPath", in_png, "-OutPath", out_txt],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=90, creationflags=0x08000000)  # CREATE_NO_WINDOW
        if not os.path.exists(out_txt):
            raise RuntimeError((proc.stderr or proc.stdout or "Windows OCR failed.").strip())
        words = []
        with open(out_txt, "r", encoding="utf-8") as f:
            for row in f.read().split("\n"):
                p = row.split("\t", 5)
                if len(p) < 6 or not p[5].strip():
                    continue
                try:
                    ln, x, y, w, h = int(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4])
                except ValueError:
                    continue
                words.append({"text": p[5].strip(), "line": ln,
                              "box": (x / scale, y / scale, (x + w) / scale, (y + h) / scale)})
        return words
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def ocr_tesseract(img):
    """Fallback: Tesseract (needs pytesseract and the Tesseract program)."""
    import pytesseract
    from pytesseract import Output
    for path in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                 r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
        if os.path.exists(path):
            pytesseract.pytesseract.tesseract_cmd = path
            break
    scale = _ocr_scale(img)
    d = pytesseract.image_to_data(_prepare_for_ocr(img, scale), output_type=Output.DICT)
    words, line_ids = [], {}
    for i, t in enumerate(d["text"]):
        if not t.strip() or float(d["conf"][i]) < 0:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        ln = line_ids.setdefault(key, len(line_ids))
        x, y, w, h = d["left"][i], d["top"][i], d["width"][i], d["height"][i]
        words.append({"text": t.strip(), "line": ln,
                      "box": (x / scale, y / scale, (x + w) / scale, (y + h) / scale)})
    return words


def extract_words(img):
    """Returns (words, error_message). Tries Windows OCR first, then Tesseract."""
    errors = []
    for engine in (ocr_windows, ocr_tesseract):
        try:
            return engine(img), None
        except Exception as e:
            errors.append("%s: %s" % (engine.__name__, e))
    return [], "Could not read text from this screenshot.\n\n" + "\n".join(errors)


def layout_text(words, idxs):
    """Rebuild the text of the chosen OCR words so it keeps the look of the screenshot:
    centered text stays centered, indents and wide gaps are kept, and paragraph gaps
    become blank lines. Spacing is approximate (the picture uses a proportional font)."""
    chosen = [words[i] for i in sorted(idxs)]
    if not chosen:
        return ""
    by_line = {}
    for w in chosen:
        by_line.setdefault(w["line"], []).append(w)
    lines = []
    for ws in by_line.values():
        ws.sort(key=lambda w: w["box"][0])
        lines.append({
            "words": ws,
            "x0": min(w["box"][0] for w in ws), "x1": max(w["box"][2] for w in ws),
            "y0": min(w["box"][1] for w in ws), "y1": max(w["box"][3] for w in ws),
            "text": " ".join(w["text"] for w in ws)})
    # merge OCR lines that sit on the same visual row (e.g. two columns), then sort top to bottom
    lines.sort(key=lambda l: (l["y0"] + l["y1"]) / 2)
    rows = []
    for l in lines:
        if rows:
            r = rows[-1]
            ov = min(r["y1"], l["y1"]) - max(r["y0"], l["y0"])
            if ov > 0.6 * min(r["y1"] - r["y0"], l["y1"] - l["y0"]):
                r["words"] = sorted(r["words"] + l["words"], key=lambda w: w["box"][0])
                r["x0"], r["x1"] = min(r["x0"], l["x0"]), max(r["x1"], l["x1"])
                r["y0"], r["y1"] = min(r["y0"], l["y0"]), max(r["y1"], l["y1"])
                r["text"] = " ".join(w["text"] for w in r["words"])
                continue
        rows.append(dict(l))
    lines = rows

    def median(v):
        v = sorted(v)
        return v[len(v) // 2]

    long_lines = [l for l in lines if len(l["text"]) >= 4] or lines
    cw = max(2.0, median([(l["x1"] - l["x0"]) / max(1, len(l["text"])) for l in long_lines]))
    mh = max(4.0, median([w["box"][3] - w["box"][1] for l in lines for w in l["words"]]))

    # decide: are most lines centered, or left-aligned?
    tol = max(3 * cw, 6)
    centers = [(l["x0"] + l["x1"]) / 2 for l in lines]
    lefts = [l["x0"] for l in lines]
    mc, ml = median(centers), median(lefts)
    n_center = sum(1 for c in centers if abs(c - mc) <= tol)
    n_left = sum(1 for x in lefts if abs(x - ml) <= tol)
    centered_mode = len(lines) >= 2 and n_center > n_left

    def build(l, start_col):
        out, col, prev_x1 = "", start_col, None
        for w in l["words"]:
            if prev_x1 is None:
                sp = 0
            else:
                gap = w["box"][0] - prev_x1
                sp = max(1, int(round(gap / cw))) if gap > 2.5 * cw else 1
            out += " " * sp + w["text"]
            prev_x1 = w["box"][2]
        return " " * max(0, start_col) + out

    cols = []
    for l, c in zip(lines, centers):
        if centered_mode and abs(c - mc) <= tol:
            cols.append(int(round(c / cw - len(l["text"]) / 2.0)))
        else:
            cols.append(int(round(l["x0"] / cw)))
    base = min(cols)
    out, prev = [], None
    for l, col in zip(lines, cols):
        if prev is not None:
            gap = l["y0"] - prev["y1"]
            if gap > 0.8 * mh:
                out.extend([""] * (2 if gap > 4 * mh else 1))
        out.append(build(l, min(col - base, 160)).rstrip())
        prev = l
    return "\n".join(out)


# --------------------------------------------------------------------------
# Windows helpers: clipboard, window list, saving
# --------------------------------------------------------------------------
def copy_image_to_clipboard(img):
    """Put an image on the Windows clipboard so Ctrl+V pastes it anywhere."""
    out = io.BytesIO()
    img.convert("RGB").save(out, "BMP")
    data = out.getvalue()[14:]  # drop the BMP file header, keep the DIB
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.OpenClipboard.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    handle = k32.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE | GMEM_ZEROINIT
    if not handle:
        return False
    ptr = k32.GlobalLock(handle)
    ctypes.memmove(ptr, data, len(data))
    k32.GlobalUnlock(handle)
    opened = False
    for _ in range(20):
        if u32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False
    try:
        u32.EmptyClipboard()
        ok = bool(u32.SetClipboardData(8, handle))  # CF_DIB
    finally:
        u32.CloseClipboard()
    STATE["ignore_seq"] = u32.GetClipboardSequenceNumber()
    return ok


def copy_text_to_clipboard(root, text):
    try:
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()
        STATE["ignore_seq"] = ctypes.windll.user32.GetClipboardSequenceNumber()
        STATE["armed_until"] = 0.0
        return True
    except Exception:
        return False


def list_windows():
    """Rectangles (x0, y0, x1, y1) of visible top-level windows, front-most first.
    Used so hovering a window highlights it and one click selects it."""
    import ctypes.wintypes as wt
    rects = []
    try:
        u32, dwm = ctypes.windll.user32, ctypes.windll.dwmapi
        u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.IsIconic.argtypes = [wt.HWND]
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        dwm.DwmGetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

        def cb(hwnd, lparam):
            try:
                if not hwnd or not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
                    return True
                cloaked = ctypes.c_int(0)
                dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
                if cloaked.value:
                    return True
                r = wt.RECT()
                if dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:  # frame bounds
                    u32.GetWindowRect(hwnd, ctypes.byref(r))
                if r.right - r.left >= 30 and r.bottom - r.top >= 30:
                    rects.append((r.left, r.top, r.right, r.bottom))
            except Exception:
                pass
            return True

        u32.EnumWindows(enum_proc(cb), 0)
    except Exception:
        pass
    return rects


def save_image(img, parent=None):
    """Ask where to save (PNG or JPG). Returns the path or None."""
    name = datetime.now().strftime("screenshot-%Y%m%d-%H%M%S.png")
    try:
        os.makedirs(SAVE_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            parent=parent, initialdir=SAVE_DIR, initialfile=name, defaultextension=".png",
            filetypes=[("PNG image", "*.png"), ("JPEG image", "*.jpg")])
    except Exception:
        path = os.path.join(SAVE_DIR, name)
    if not path:
        return None
    img.convert("RGB").save(path)
    return path


def background_watchers(q):
    """Thread: Ctrl+Shift+A hotkey + detect Win+Shift+S snips landing on the clipboard."""
    import ctypes.wintypes as wt
    u32 = ctypes.windll.user32

    def hotkey_loop():
        MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x0002, 0x0004, 0x4000
        ok_a = u32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, 0x41)   # Ctrl+Shift+A
        ok_m = u32.RegisterHotKey(None, 2, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, 0x4D)   # Ctrl+Shift+M
        if not ok_a:
            q.put("hotkey_failed")
        if not (ok_a or ok_m):
            return
        msg = wt.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == 0x0312:  # WM_HOTKEY
                q.put("phone" if msg.wParam == 2 else "capture")

    threading.Thread(target=hotkey_loop, daemon=True).start()
    q.put("ready")

    VK_LWIN, VK_RWIN, VK_SHIFT, VK_S = 0x5B, 0x5C, 0x10, 0x53
    last_seq = u32.GetClipboardSequenceNumber()

    def down(vk):
        return bool(u32.GetAsyncKeyState(vk) & 0x8000)

    while True:
        time.sleep(0.08)
        if (down(VK_LWIN) or down(VK_RWIN)) and down(VK_SHIFT) and down(VK_S):
            STATE["armed_until"] = time.time() + 60  # time allowed to drag the selection
        seq = u32.GetClipboardSequenceNumber()
        if seq != last_seq:
            last_seq = seq
            if time.time() < STATE["armed_until"] and seq != STATE["ignore_seq"]:
                q.put("clip")


# --------------------------------------------------------------------------
# Screen recording (area + pause).  Needs: pip install opencv-python numpy
# --------------------------------------------------------------------------
def hide_from_capture(win):
    """Keep a window (the record bar) out of the recording (Windows 10 2004+)."""
    try:
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetAncestor(win.winfo_id(), 2) or win.winfo_id()
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE
    except Exception:
        pass


def save_video(tmp_path, parent=None):
    """Ask where to save the finished recording. Returns the path or None."""
    name = datetime.now().strftime("screen-%Y%m%d-%H%M%S.mp4")
    try:
        os.makedirs(VIDEO_DIR, exist_ok=True)
    except Exception:
        pass
    try:
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(
            parent=parent, initialdir=VIDEO_DIR, initialfile=name, defaultextension=".mp4",
            filetypes=[("MP4 video", "*.mp4")])
    except Exception:
        path = os.path.join(VIDEO_DIR, name)
    if not path:
        return None
    shutil.move(tmp_path, path)
    return path


class Recorder:
    """Grabs the chosen screen area ~15 times a second into an .mp4 file.
    While paused nothing is written, so the video simply skips that time."""
    FPS = 15

    def __init__(self, region, path):
        import cv2
        import numpy
        self.cv2, self.np = cv2, numpy
        x0, y0, x1, y1 = region
        self.w, self.h = (x1 - x0) // 2 * 2, (y1 - y0) // 2 * 2     # video needs even sizes
        self.region = (x0, y0, x0 + self.w, y0 + self.h)
        self.writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), self.FPS, (self.w, self.h))
        if not self.writer.isOpened():
            raise RuntimeError("Could not create the video file.")
        self.paused = False
        self.stopping = False
        self.frames = 0
        self.active = 0.0          # seconds recorded (pauses not counted)
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stopping = True
        self.thread.join(timeout=5)
        try:
            self.writer.release()
        except Exception:
            pass

    def _cursor(self, img):
        try:
            import ctypes.wintypes as wt
            pt = wt.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            cx, cy = pt.x - self.region[0], pt.y - self.region[1]
            if not (0 <= cx < self.w and 0 <= cy < self.h):
                return
            d = ImageDraw.Draw(img)
            if ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000:     # left button held
                d.ellipse((cx - 16, cy - 16, cx + 16, cy + 16), outline="#ffd600", width=3)
            d.polygon([(cx, cy), (cx, cy + 17), (cx + 4, cy + 13), (cx + 8, cy + 20),
                       (cx + 11, cy + 18), (cx + 7, cy + 11), (cx + 12, cy + 11)],
                      fill="white", outline="black")
        except Exception:
            pass

    def _run(self):
        period = 1.0 / self.FPS
        t_prev = time.perf_counter()
        while not self.stopping:
            now = time.perf_counter()
            if self.paused:
                t_prev = now
                time.sleep(0.03)
                continue
            self.active += now - t_prev
            t_prev = now
            try:
                img = ImageGrab.grab(bbox=self.region).convert("RGB")
            except Exception:
                time.sleep(0.05)
                continue
            if img.size != (self.w, self.h):
                img = img.resize((self.w, self.h))
            self._cursor(img)
            frame = self.np.ascontiguousarray(self.np.asarray(img)[:, :, ::-1])   # RGB -> BGR
            target = int(self.active * self.FPS) + 1       # keep the video in real time
            while self.frames < target:
                self.writer.write(frame)
                self.frames += 1
            wait = period - (time.perf_counter() - now)
            if wait > 0:
                time.sleep(wait)


class RecordBar:
    """Red frame around the area + a small floating bar: timer, Pause / Resume, Stop, Discard."""

    def __init__(self, app, region):
        self.app = app
        self.tmp = os.path.join(tempfile.gettempdir(), "annot_rec_%d.mp4" % int(time.time()))
        self.rec = Recorder(region, self.tmp)
        x0, y0, x1, y1 = self.rec.region
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()

        # frame just outside the recorded area (so it is never part of the video)
        self.strips = []
        t = 3
        for gx, gy, gw, gh in ((x0 - t, y0 - t, x1 - x0 + 2 * t, t), (x0 - t, y1, x1 - x0 + 2 * t, t),
                               (x0 - t, y0, t, y1 - y0), (x1, y0, t, y1 - y0)):
            s_ = tk.Toplevel(app.root)
            s_.overrideredirect(True)
            s_.attributes("-topmost", True)
            s_.configure(bg="#ff1744")
            s_.geometry("%dx%d%+d%+d" % (gw, gh, gx, gy))
            hide_from_capture(s_)
            self.strips.append(s_)

        bg = "#222222"
        self.bar = tk.Toplevel(app.root)
        self.bar.overrideredirect(True)
        self.bar.attributes("-topmost", True)
        self.bar.configure(bg="#555555")
        inner = tk.Frame(self.bar, bg=bg, padx=8, pady=6)
        inner.pack(padx=1, pady=1)
        self.lbl = tk.Label(inner, text="\u25CF REC 00:00", bg=bg, fg="#ff5252", width=13,
                            font=(UI_FONT, 11, "bold"), cursor="fleur")
        self.lbl.pack(side="left", padx=(0, 8))

        def mk(text, cmd, color):
            b = tk.Button(inner, text=text, command=cmd, bg=color, fg="white", relief="flat",
                          activebackground="#555555", activeforeground="white", padx=12, pady=3,
                          font=(UI_FONT, 10, "bold"))
            b.pack(side="left", padx=2)
            return b

        self.pause_btn = mk("\u275A\u275A Pause", self.toggle_pause, "#ef6c00")
        mk("\u25A0 Stop & save", lambda: self.finish(True), "#2e7d32")
        mk("\u2715 Discard", self.discard, "#8e2424")
        self.lbl.bind("<ButtonPress-1>", self._drag_start)
        self.lbl.bind("<B1-Motion>", self._drag)

        self.bar.update_idletasks()
        bw, bh = self.bar.winfo_reqwidth(), self.bar.winfo_reqheight()
        bx = max(4, min((x0 + x1) // 2 - bw // 2, sw - bw - 4))
        if y1 + t + 10 + bh < sh:
            by = y1 + t + 10
        elif y0 - t - 10 - bh > 0:
            by = y0 - t - 10 - bh
        else:
            by = max(4, y1 - bh - 12)        # full-screen area: bar sits inside, hidden from the video
        self.bar.geometry("+%d+%d" % (bx, by))
        hide_from_capture(self.bar)

        self.blink = True
        self.closed = False
        self.rec.start()
        self.tick()

    def _drag_start(self, e):
        self._dx, self._dy = e.x_root - self.bar.winfo_x(), e.y_root - self.bar.winfo_y()

    def _drag(self, e):
        self.bar.geometry("+%d+%d" % (e.x_root - self._dx, e.y_root - self._dy))

    def tick(self):
        if self.closed:
            return
        sec = int(self.rec.active)
        stamp = "%02d:%02d" % (sec // 60, sec % 60) if sec < 3600 else "%d:%02d:%02d" % (sec // 3600, sec // 60 % 60, sec % 60)
        if self.rec.paused:
            self.lbl.config(text="\u275A\u275A PAUSED " + stamp, fg="#ffb300")
        else:
            self.blink = not self.blink
            self.lbl.config(text="%s REC %s" % ("\u25CF" if self.blink else "\u25CB", stamp), fg="#ff5252")
        self.bar.after(400, self.tick)

    def toggle_pause(self):
        self.rec.paused = not self.rec.paused
        self.pause_btn.config(text="\u25B6 Resume" if self.rec.paused else "\u275A\u275A Pause")
        for s_ in self.strips:
            s_.configure(bg="#ffb300" if self.rec.paused else "#ff1744")

    def _close_windows(self):
        self.closed = True
        for w in self.strips + [self.bar]:
            try:
                w.destroy()
            except Exception:
                pass
        self.app.recorder = None

    def discard(self):
        was_paused = self.rec.paused
        self.rec.paused = True
        from tkinter import messagebox
        self.bar.attributes("-topmost", False)
        ok = messagebox.askyesno("Discard recording", "Throw this recording away?", parent=self.bar)
        self.bar.attributes("-topmost", True)
        if not ok:
            self.rec.paused = was_paused
            return
        self.rec.stop()
        try:
            os.remove(self.tmp)
        except Exception:
            pass
        self._close_windows()

    def finish(self, save):
        self.rec.stop()
        for s_ in self.strips:
            try:
                s_.destroy()
            except Exception:
                pass
        path = None
        if save and self.rec.frames > 0:
            self.bar.attributes("-topmost", False)
            try:
                path = save_video(self.tmp, self.bar)
            except Exception as e:
                self.app.toast("Could not save the video: %s" % e)
        if not path:
            try:
                os.remove(self.tmp)
            except Exception:
                pass
        self._close_windows()
        if path:
            self.app.toast("Recording saved  " + path)
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            except Exception:
                pass


# --------------------------------------------------------------------------
# Phone mirroring (Android over USB) using scrcpy + adb
# --------------------------------------------------------------------------
def find_phone_tools():
    """Returns (scrcpy_exe, adb_exe), or (None, None) if scrcpy is not installed yet.
    Looks in a 'scrcpy' folder next to this script, in the app's download folder, then in PATH."""
    roots = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "scrcpy"), TOOLS_DIR]
    for root in roots:
        if os.path.isdir(root):
            for d, _dirs, files in os.walk(root):
                if "scrcpy.exe" in files and "adb.exe" in files:
                    return os.path.join(d, "scrcpy.exe"), os.path.join(d, "adb.exe")
    sc = shutil.which("scrcpy")
    if sc:
        adb = os.path.join(os.path.dirname(sc), "adb.exe")
        if not os.path.exists(adb):
            adb = shutil.which("adb")
        if adb:
            return sc, adb
    return None, None


def parse_adb_devices(text):
    """'adb devices -l' output -> {serial: (state, model)}"""
    import re
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("*") or line.startswith("List of"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        m = re.search(r"model:(\S+)", line)
        out[parts[0]] = (parts[1], m.group(1).replace("_", " ") if m else parts[0])
    return out


def list_devices(adb):
    r = subprocess.run([adb, "devices", "-l"], stdin=subprocess.DEVNULL, capture_output=True,
                       text=True, timeout=15, creationflags=0x08000000)
    return parse_adb_devices(r.stdout)


def download_scrcpy():
    """Download the latest scrcpy for Windows (it includes adb) into TOOLS_DIR. Returns (ok, message)."""
    import json
    import re
    import struct
    import urllib.request
    import zipfile
    try:
        arch = "win64" if struct.calcsize("P") == 8 else "win32"
        req = urllib.request.Request("https://api.github.com/repos/Genymobile/scrcpy/releases/latest",
                                     headers={"User-Agent": "screenshot-annotator"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        asset = next(a for a in data["assets"] if re.match(r"scrcpy-%s-.*\.zip$" % arch, a["name"]))
        os.makedirs(TOOLS_DIR, exist_ok=True)
        zpath = os.path.join(tempfile.gettempdir(), asset["name"])
        req = urllib.request.Request(asset["browser_download_url"],
                                     headers={"User-Agent": "screenshot-annotator"})
        with urllib.request.urlopen(req, timeout=60) as r, open(zpath, "wb") as f:
            shutil.copyfileobj(r, f)
        with zipfile.ZipFile(zpath) as z:
            z.extractall(TOOLS_DIR)
        os.remove(zpath)
        if find_phone_tools()[0]:
            return True, "scrcpy %s installed." % data.get("tag_name", "")
        return False, "Downloaded, but scrcpy.exe was not found in the package."
    except Exception as e:
        return False, ("Could not download scrcpy (%s).\n\nDownload it by hand from\n"
                       "https://github.com/Genymobile/scrcpy/releases\nand unzip it into a folder named "
                       "'scrcpy' next to annotator.pyw." % e)


def phone_watcher(app):
    """Thread: every 2 s ask adb which phones are plugged in and tell the Tk thread."""
    while True:
        try:
            _sc, adb = find_phone_tools()
            if adb is None:
                app.q.put(("phone_devices", None))
            elif app.phone_watch:
                app.q.put(("phone_devices", list_devices(adb)))
        except Exception:
            pass
        time.sleep(2)


# --------------------------------------------------------------------------
# Capture overlay: select -> edit (like Feishu / Lark)
# --------------------------------------------------------------------------
TOOLS = [("rect", "\u25AD Box"), ("ellipse", "\u25EF Oval"), ("arrow", "\u2197 Arrow"),
         ("line", "\u2571 Line"), ("pen", "\u270E Pen"), ("marker", "\u25AC Marker"),
         ("text", "T Text"), ("tbox", "\u25A4 Text box"), ("mosaic", "\u25A6 Mosaic"),
         ("mosaicb", "\u25A9 Mosaic brush"), ("num", "\u2460 Number")]

HANDLE_CURSORS = {"nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw", "sw": "size_ne_sw",
                  "n": "sb_v_double_arrow", "s": "sb_v_double_arrow",
                  "e": "sb_h_double_arrow", "w": "sb_h_double_arrow"}


class Capture:
    HANDLE = 5

    def __init__(self, app, screen, wins=None, snip=None):
        self.app = app
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()
        self.snip_mode = snip is not None
        if self.snip_mode:       # a Win+Shift+S snip: show it centred and go straight to editing
            self.W, self.H = max(sw, snip.width), max(sh, snip.height)
            bg = Image.new("RGBA", (self.W, self.H), (32, 32, 32, 255))
            ox, oy = (self.W - snip.width) // 2, (self.H - snip.height) // 2
            bg.paste(snip.convert("RGBA"), (ox, oy))
            self.sel = (ox, oy, ox + snip.width, oy + snip.height)
            self.state = "edit"
        else:
            bg = screen.convert("RGBA")
            self.W, self.H = bg.size
            self.sel = None
            self.state = "select"
        self.bg = bg
        self.cache = bg.copy()
        self.dark = Image.blend(bg, Image.new("RGBA", bg.size, (0, 0, 0, 255)), 0.5)
        self.wins = wins or []
        self.hover = None
        self.mx = self.my = -1
        self.color_fmt = 0       # 0 = RGB, 1 = HEX (magnifier)

        self.anns, self.redo_stack = [], []
        self.cur = None
        self.tool = None
        self.color = "#ff5252"
        self.lw = 4
        self.fs = 28
        self.fill_var = tk.BooleanVar(value=False)
        self.keep_layout = tk.BooleanVar(value=True)
        self.editor = None
        self.edit_kind = self.edit_ann = None
        self.edit_pos = (0, 0)
        self.edit_fs = 28
        self.drag = None
        self.drag_h = None
        self.start = (0, 0)
        self.sel0 = None
        self.prev_sel = None
        self.moved = False
        self._pending = False
        self._dialog = False

        self.ocr_words = None
        self.ocr_for = None
        self.ocr_busy = False
        self.sel_words = set()
        self.ocr_kind = None
        self.band = None
        self.anchor = 0
        self._ocr_pending = False

        self.top = tk.Toplevel(app.root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.geometry("%dx%d+0+0" % (self.W, self.H))
        self.canvas = tk.Canvas(self.top, width=self.W, height=self.H, highlightthickness=0,
                                bd=0, cursor="crosshair", bg="black")
        self.canvas.pack()
        self.dark_photo = ImageTk.PhotoImage(self.dark.convert("RGB"))
        self.canvas.create_image(0, 0, anchor="nw", image=self.dark_photo)
        self.bright_id = self.canvas.create_image(0, 0, anchor="nw", state="hidden")
        self.bright_photo = None
        self.loupe_photo = None

        self.build_panels()

        c = self.canvas
        c.bind("<ButtonPress-1>", self.on_press)
        c.bind("<B1-Motion>", self.on_drag)
        c.bind("<ButtonRelease-1>", self.on_release)
        c.bind("<Motion>", self.on_motion)
        c.bind("<Double-Button-1>", self.on_double)
        c.bind("<Button-3>", self.on_right)
        t = self.top
        t.bind("<Escape>", lambda e: self.on_escape())
        t.bind("<FocusOut>", lambda e: self.top.after(200, self.check_focus))
        t.bind("<Return>", lambda e: self.key_enter())
        t.bind("<Control-c>", lambda e: self.key_copy())
        t.bind("<Control-a>", lambda e: self.ocr_select_all() if self.state == "ocr" else None)
        t.bind("<Control-s>", lambda e: self.save_file() if self.state == "edit" else None)
        t.bind("<Control-z>", lambda e: self.undo())
        t.bind("<Control-y>", lambda e: self.redo())
        t.bind("<Control-Shift-Z>", lambda e: self.redo())
        t.bind("<KeyPress-c>", lambda e: self.copy_color())
        t.bind("<KeyPress-C>", lambda e: self.copy_color())
        t.bind("<KeyPress-Shift_L>", lambda e: self.toggle_fmt())
        t.bind("<KeyPress-Shift_R>", lambda e: self.toggle_fmt())
        for key, d in (("Left", (-1, 0)), ("Right", (1, 0)), ("Up", (0, -1)), ("Down", (0, 1))):
            t.bind("<%s>" % key, lambda e, d=d: self.nudge(*d))

        if self.snip_mode:
            self.show_panel(self.panel)
        self.update_view()
        self.top.update()
        self.top.lift()
        self.top.focus_force()

    def check_focus(self):
        """Alt+Tab (or clicking another app): close the frozen overlay so it never
        covers the app you switched to (e.g. Notepad)."""
        if self._dialog:
            return
        try:
            if self.top.winfo_exists() and self.top.focus_displayof() is None:
                self.close()
        except Exception:
            pass

    # ---- toolbars ----------------------------------------------------------
    def build_panels(self):
        bg = "#222222"
        self.panel = tk.Frame(self.top, bg=bg, padx=6, pady=5, highlightthickness=1,
                              highlightbackground="#555555")
        row1 = tk.Frame(self.panel, bg=bg)
        row1.pack()
        self.opt_row = tk.Frame(self.panel, bg=bg)
        row3 = tk.Frame(self.panel, bg=bg)
        row3.pack(pady=(5, 0))

        def mk(parent, text, cmd, color="#333333", bold=False, padx=8):
            b = tk.Button(parent, text=text, command=cmd, bg=color, fg="white",
                          activebackground="#555555", activeforeground="white", relief="flat",
                          padx=padx, pady=3, font=(UI_FONT, 9, "bold" if bold else "normal"))
            b.pack(side="left", padx=2)
            return b

        self.tool_btns = {}
        for key, label in TOOLS:
            self.tool_btns[key] = mk(row1, label, lambda k=key: self.set_tool(k))

        # options row (shown when a tool is active)
        o = self.opt_row
        tk.Checkbutton(o, text="Fill", variable=self.fill_var, bg=bg, fg="white",
                       selectcolor="#555555", activebackground=bg, activeforeground="white",
                       font=(UI_FONT, 9)).pack(side="left", padx=(0, 6))
        self.swatches = {}
        for c in COLORS:
            b = tk.Button(o, bg=c, activebackground=c, width=2, relief="flat", bd=0,
                          highlightthickness=2, highlightbackground=bg,
                          command=lambda col=c: self.set_color(col))
            b.pack(side="left", padx=2)
            self.swatches[c] = b

        def slider(label, lo, hi, init, setter):
            tk.Label(o, text=label, bg=bg, fg="white", font=(UI_FONT, 9)).pack(side="left", padx=(10, 2))
            sc = tk.Scale(o, from_=lo, to=hi, orient="horizontal", showvalue=False, length=80,
                          bg=bg, fg="white", troughcolor="#555555", highlightthickness=0,
                          command=lambda v: setter(int(float(v))))
            sc.set(init)
            sc.pack(side="left")

        slider("Size", 2, 16, self.lw, lambda v: setattr(self, "lw", v))
        slider("Text size", 14, 72, self.fs, lambda v: setattr(self, "fs", v))

        # actions
        mk(row3, "Undo", self.undo)
        mk(row3, "Redo", self.redo)
        mk(row3, "Pin", self.pin, "#00796b", True, 12)
        self.ocr_btn = mk(row3, "Screenshot to OCR", self.run_ocr, "#6a1b9a", True, 12)
        self.long_btn = mk(row3, "Long screenshot", self.start_long, "#37474f", True, 12)
        self.rec_btn = mk(row3, "\u25CF Record", self.start_record, "#c62828", True, 12)
        mk(row3, "Save", self.save_file, "#333333", False, 12)
        mk(row3, "\u2715 Cancel", self.cancel, "#8e2424", True, 12)
        mk(row3, "\u2713 Copy", self.copy, "#2e7d32", True, 14)

        # OCR toolbar
        self.ocr_panel = tk.Frame(self.top, bg=bg, padx=8, pady=6, highlightthickness=1,
                                  highlightbackground="#555555")
        self.ocr_hint = tk.Label(self.ocr_panel, bg=bg, fg="#ffd54f", font=(UI_FONT, 10, "bold"))
        self.ocr_hint.pack()
        orow = tk.Frame(self.ocr_panel, bg=bg)
        orow.pack(pady=(6, 0))
        mk(orow, "Select all", self.ocr_select_all, padx=12)
        mk(orow, "Clear", self.ocr_clear, padx=12)
        tk.Checkbutton(orow, text="Keep layout", variable=self.keep_layout, bg=bg, fg="white",
                       selectcolor="#555555", activebackground=bg, activeforeground="white",
                       font=(UI_FONT, 9)).pack(side="left", padx=(2, 6))
        self.copy_text_btn = mk(orow, "Copy text", self.ocr_copy, "#2e7d32", True, 12)
        mk(orow, "Back to editing", self.exit_ocr_mode, padx=12)
        mk(orow, "Cancel", self.cancel, "#8e2424", True, 12)

        self.set_color(self.color)
        if not self.snip_mode:
            pass
        else:
            self.long_btn.config(state="disabled")
            self.rec_btn.config(state="disabled")

    def show_panel(self, w):
        for p in (self.panel, self.ocr_panel):
            p.place_forget()
        if self.sel is None:
            return
        w.update_idletasks()
        pw, ph = w.winfo_reqwidth(), w.winfo_reqheight()
        x0, y0, x1, y1 = self.sel
        x = max(4, min(x1 - pw, self.W - pw - 4))
        y = y1 + 8
        if y + ph > self.H - 4:
            y = y0 - ph - 8
            if y < 4:
                y = max(4, y1 - ph - 8)
        w.place(x=x, y=y)
        w.lift()

    def hide_panels(self):
        self.panel.place_forget()
        self.ocr_panel.place_forget()

    def set_tool(self, key):
        self.commit_editor()
        self.tool = None if key == self.tool else key
        for k, b in self.tool_btns.items():
            b.config(bg=ACCENT if k == self.tool else "#333333")
        if self.tool:
            self.opt_row.pack(pady=(5, 0), before=self.panel.winfo_children()[-1])
        else:
            self.opt_row.pack_forget()
        self.update_cursor()
        self.show_panel(self.panel)

    def set_color(self, col):
        self.color = col
        for c, b in self.swatches.items():
            b.config(highlightbackground="white" if c == col else "#222222")

    def update_cursor(self, x=None, y=None):
        cur = "crosshair"
        if self.state == "ocr":
            cur = "xterm"
        elif self.state == "edit":
            if self.tool == "text":
                cur = "xterm"
            elif self.tool:
                cur = "crosshair"
            else:
                cur = "arrow"
            if x is not None and not self.snip_mode:
                h = self.handle_at(x, y)
                if h:
                    cur = HANDLE_CURSORS[h]
                elif not self.tool and self.inside(x, y):
                    cur = "fleur"
        self.canvas.config(cursor=cur)

    # ---- geometry helpers --------------------------------------------------
    def clip_rect(self, x0, y0, x1, y1):
        x0, x1 = sorted((x0, x1))
        y0, y1 = sorted((y0, y1))
        return (max(0, int(x0)), max(0, int(y0)), min(self.W, int(x1)), min(self.H, int(y1)))

    def inside(self, x, y):
        return self.sel is not None and self.sel[0] <= x <= self.sel[2] and self.sel[1] <= y <= self.sel[3]

    def handle_points(self):
        x0, y0, x1, y1 = self.sel
        mx, my = (x0 + x1) // 2, (y0 + y1) // 2
        return {"nw": (x0, y0), "n": (mx, y0), "ne": (x1, y0), "e": (x1, my),
                "se": (x1, y1), "s": (mx, y1), "sw": (x0, y1), "w": (x0, my)}

    def handle_at(self, x, y):
        if self.sel is None or self.snip_mode or self.state != "edit":
            return None
        for name, (hx, hy) in self.handle_points().items():
            if abs(x - hx) <= self.HANDLE + 4 and abs(y - hy) <= self.HANDLE + 4:
                return name
        return None

    # ---- rendering ---------------------------------------------------------
    def set_bright(self, img, rect):
        if rect is None or rect[2] - rect[0] < 1 or rect[3] - rect[1] < 1:
            self.canvas.itemconfig(self.bright_id, state="hidden")
            return
        self.bright_photo = ImageTk.PhotoImage(img.crop(rect).convert("RGB"))
        self.canvas.itemconfig(self.bright_id, image=self.bright_photo, state="normal")
        self.canvas.coords(self.bright_id, rect[0], rect[1])

    def update_view(self, source=None):
        c = self.canvas
        c.delete("ui")
        rect = self.sel if self.sel else (self.hover if self.state == "select" else None)
        self.set_bright(source if source is not None else self.cache, rect)
        if rect:
            x0, y0, x1, y1 = rect
            c.create_rectangle(x0, y0, x1, y1, outline=ACCENT, width=2, tags="ui")
            label = "%d \u00D7 %d" % (x1 - x0, y1 - y0)
            ly = y0 - 26 if y0 >= 30 else y0 + 4
            lx = x0 if y0 >= 30 else x0 + 4
            tid = c.create_text(lx + 6, ly + 3, anchor="nw", text=label, fill="white",
                                font=(UI_FONT, 9, "bold"), tags="ui")
            bb = c.bbox(tid)
            if bb:
                bgid = c.create_rectangle(bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2,
                                          fill="#222222", outline="", tags="ui")
                c.tag_lower(bgid, tid)
        if self.sel and self.state == "edit" and not self.snip_mode:
            for hx, hy in self.handle_points().values():
                r = self.HANDLE
                c.create_rectangle(hx - r, hy - r, hx + r, hy + r, fill="white", outline=ACCENT,
                                   width=2, tags="ui")
        if self.state == "select" and self.mx >= 0 and self.drag != "new":
            self.draw_loupe()
        elif self.state == "select" and self.drag == "new" and self.mx >= 0:
            self.draw_loupe()

    def draw_loupe(self):
        c = self.canvas
        x, y = self.mx, self.my
        n, z = 15, 8
        half = n // 2
        patch = self.bg.crop((x - half, y - half, x + half + 1, y + half + 1)).convert("RGB")
        patch = patch.resize((n * z, n * z), Image.NEAREST)
        self.loupe_photo = ImageTk.PhotoImage(patch)
        size = n * z
        bw, bh = size, size + 54
        px = x + 22 if x + 22 + bw < self.W else x - 22 - bw
        py = y + 22 if y + 22 + bh < self.H else y - 22 - bh
        c.create_rectangle(px - 2, py - 2, px + bw + 2, py + bh + 2, fill="#222222",
                           outline="#888888", tags="ui")
        c.create_image(px, py, anchor="nw", image=self.loupe_photo, tags="ui")
        cx0, cy0 = px + half * z, py + half * z
        c.create_rectangle(cx0, cy0, cx0 + z, cy0 + z, outline="#ff1744", width=1, tags="ui")
        try:
            r, g, b = self.bg.getpixel((x, y))[:3]
        except Exception:
            r = g = b = 0
        col = "#%02X%02X%02X" % (r, g, b) if self.color_fmt else "RGB(%d, %d, %d)" % (r, g, b)
        c.create_text(px + 4, py + size + 4, anchor="nw", fill="white", font=(UI_FONT, 9),
                      text="(%d, %d)   %s" % (x, y, col), tags="ui")
        c.create_text(px + 4, py + size + 24, anchor="nw", fill="#bbbbbb", font=(UI_FONT, 8),
                      text="Shift: switch format   C: copy color", tags="ui")

    def rebuild(self):
        self.cache = self.bg.copy()
        for a in self.anns:
            safe_draw(self.cache, a)
        self.update_view()

    def schedule_preview(self):
        if self._pending:
            return
        self._pending = True
        self.top.after(15, self.preview)

    def preview(self):
        self._pending = False
        if not self.cur:
            return
        frame = self.cache.copy()
        safe_draw(frame, self.cur)
        self.update_view(frame)

    def push(self, a):
        self.anns.append(a)
        self.redo_stack.clear()
        self.rebuild()

    # ---- mouse -------------------------------------------------------------
    def on_motion(self, e):
        self.mx, self.my = e.x, e.y
        if self.state == "select":
            self.hover = None
            for r in self.wins:
                if r[0] <= e.x < r[2] and r[1] <= e.y < r[3]:
                    self.hover = self.clip_rect(*r)
                    break
            self.update_view()
        elif self.state == "edit":
            self.update_cursor(e.x, e.y)

    def on_press(self, e):
        if self.editor:
            self.commit_editor()
            return
        self.mx, self.my = e.x, e.y
        if self.state == "ocr":
            self.ocr_press(e)
            return
        if self.state == "select":
            self.drag, self.start, self.moved = "new", (e.x, e.y), False
            return
        h = self.handle_at(e.x, e.y)
        if h:
            self.drag, self.drag_h, self.sel0 = "resize", h, self.sel
            return
        if self.tool and self.inside(e.x, e.y):
            self.begin_draw(e)
            return
        if not self.snip_mode:
            if not self.tool and self.inside(e.x, e.y):
                self.drag, self.start, self.sel0 = "move", (e.x, e.y), self.sel
                return
            if not self.inside(e.x, e.y):          # click outside: start a new selection
                self.prev_sel = self.sel
                self.drag, self.start, self.moved = "new", (e.x, e.y), False
                self.hide_panels()

    def begin_draw(self, e):
        if self.tool == "num":
            n = sum(1 for a in self.anns if a["type"] == "num") + 1
            self.push({"type": "num", "color": self.color, "lw": self.lw, "fs": self.fs,
                       "x": e.x, "y": e.y, "n": n})
            return
        if self.tool == "text":
            self.open_editor(e.x, e.y, 380, int(self.fs * 2.6), "text", None)
            return
        self.cur = {"type": self.tool, "color": self.color, "lw": self.lw,
                    "fill": self.fill_var.get(), "pts": [(e.x, e.y)],
                    "box": (e.x, e.y, e.x, e.y), "fs": self.fs}
        self.drag = "draw"
        self.schedule_preview()

    def on_drag(self, e):
        self.mx, self.my = e.x, e.y
        if self.state == "ocr":
            self.ocr_drag(e)
            return
        d = self.drag
        if d == "new":
            if not self.moved and abs(e.x - self.start[0]) + abs(e.y - self.start[1]) < 4:
                return
            self.moved = True
            self.sel = self.clip_rect(self.start[0], self.start[1], e.x, e.y)
            self.update_view()
        elif d == "move":
            x0, y0, x1, y1 = self.sel0
            dx = min(max(e.x - self.start[0], -x0), self.W - x1)
            dy = min(max(e.y - self.start[1], -y0), self.H - y1)
            self.sel = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)
            self.update_view()
            self.show_panel(self.panel)
        elif d == "resize":
            x0, y0, x1, y1 = self.sel0
            h = self.drag_h
            if "w" in h:
                x0 = e.x
            if "e" in h:
                x1 = e.x
            if "n" in h:
                y0 = e.y
            if "s" in h:
                y1 = e.y
            self.sel = self.clip_rect(x0, y0, x1, y1)
            self.update_view()
            self.show_panel(self.panel)
        elif d == "draw" and self.cur:
            a = self.cur
            if a["type"] in ("pen", "marker", "mosaicb"):
                a["pts"].append((e.x, e.y))
            else:
                a["box"] = (a["box"][0], a["box"][1], e.x, e.y)
            self.schedule_preview()

    def on_release(self, e):
        if self.state == "ocr":
            self.ocr_release(e)
            return
        d, self.drag = self.drag, None
        if d == "new":
            if not self.moved:
                if self.state == "select" and self.hover:
                    self.sel = self.hover
                elif self.state == "edit":
                    self.sel = self.prev_sel
                    self.show_panel(self.panel)
                    self.update_view()
                    return
                else:
                    return
            if self.sel is None or self.sel[2] - self.sel[0] < 5 or self.sel[3] - self.sel[1] < 5:
                self.sel = self.prev_sel if self.state == "edit" else None
                self.update_view()
                if self.state == "edit":
                    self.show_panel(self.panel)
                return
            self.state = "edit"
            self.hover = None
            self.update_view()
            self.show_panel(self.panel)
            self.update_cursor(e.x, e.y)
            return
        if d in ("move", "resize"):
            self.update_view()
            return
        if d != "draw":
            return
        a, self.cur = self.cur, None
        if not a:
            return
        if a["type"] not in ("pen", "marker", "mosaicb"):
            x0, y0, x1, y1 = a["box"]
            if abs(x1 - x0) < 3 and abs(y1 - y0) < 3:
                self.rebuild()
                return
            if a["type"] == "tbox":
                bx = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
                a["box"] = bx
                if bx[2] - bx[0] < 40 or bx[3] - bx[1] < 30:
                    self.rebuild()
                    return
                frame = self.cache.copy()
                safe_draw(frame, a)
                self.update_view(frame)
                self.open_editor(bx[0], bx[1], bx[2] - bx[0], bx[3] - bx[1], "tbox", a)
                return
        self.push(a)

    def on_double(self, e):
        if self.state == "ocr":
            i = self._word_at(e.x, e.y)
            if i is not None:
                ln = self.ocr_words[i]["line"]
                self.sel_words = {k for k, w in enumerate(self.ocr_words) if w["line"] == ln}
                self.update_ocr_status()
                self.ocr_schedule()
        elif self.state == "edit" and not self.tool and self.inside(e.x, e.y):
            self.copy()

    def on_right(self, e):
        if self.state == "ocr":
            self.exit_ocr_mode()
        elif self.state == "edit" and not self.snip_mode:
            self.state = "select"       # first right-click: back to choosing an area
            self.sel = None
            self.anns, self.redo_stack = [], []
            self.rebuild()
            self.hide_panels()
            self.update_cursor()
        else:
            self.cancel()

    # ---- keyboard ----------------------------------------------------------
    def on_escape(self):
        if self.editor:
            self.cancel_editor()
        elif self.state == "ocr":
            self.exit_ocr_mode()
        else:
            self.cancel()

    def key_enter(self):
        if not self.editor and self.state == "edit":
            self.copy()

    def key_copy(self):
        if self.editor:
            return
        if self.state == "ocr":
            self.ocr_copy()
        elif self.state == "edit":
            self.copy()

    def toggle_fmt(self):
        if self.state == "select":
            self.color_fmt ^= 1
            self.update_view()

    def copy_color(self):
        if self.state != "select" or self.mx < 0:
            return
        try:
            r, g, b = self.bg.getpixel((self.mx, self.my))[:3]
        except Exception:
            return
        text = "#%02X%02X%02X" % (r, g, b) if self.color_fmt else "%d, %d, %d" % (r, g, b)
        if copy_text_to_clipboard(self.app.root, text):
            self.close()
            self.app.toast("Color copied: " + text)

    def nudge(self, dx, dy):
        if self.editor:
            return
        if self.state == "select":
            try:
                p = ctypes.wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
                ctypes.windll.user32.SetCursorPos(p.x + dx, p.y + dy)
            except Exception:
                pass
        elif self.state == "edit" and not self.tool and not self.snip_mode and self.sel:
            x0, y0, x1, y1 = self.sel
            if x0 + dx >= 0 and x1 + dx <= self.W and y0 + dy >= 0 and y1 + dy <= self.H:
                self.sel = (x0 + dx, y0 + dy, x1 + dx, y1 + dy)
                self.update_view()
                self.show_panel(self.panel)

    # ---- text editor -------------------------------------------------------
    def open_editor(self, x, y, w, h, kind, ann):
        self.edit_kind, self.edit_ann, self.edit_pos = kind, ann, (x, y)
        fs = ann["fs"] if ann else self.fs
        self.edit_fs = fs
        if kind == "tbox" and ann.get("fill"):
            bg, fg = self.color, "#%02x%02x%02x" % contrast(self.color)
        else:
            fg = self.color
            bg = "#202020" if lum(fg) > 140 else "#fffde7"
        txt = tk.Text(self.top, font=(UI_FONT, -fs, "bold"), fg=fg, bg=bg, bd=0,
                      highlightthickness=2, highlightbackground=self.color,
                      insertbackground=fg, wrap="word", undo=True)
        if kind == "tbox":
            txt.place(x=x + 2, y=y + 2, width=w - 4, height=h - 4)
        else:
            txt.place(x=x, y=y, width=w, height=h)
        txt.lift()
        txt.focus_set()
        txt.bind("<Return>", lambda ev: (self.commit_editor(), "break")[1])
        txt.bind("<Shift-Return>", lambda ev: (txt.insert("insert", "\n"), "break")[1])
        txt.bind("<Escape>", lambda ev: (self.cancel_editor(), "break")[1])
        for k in ("<Control-c>", "<Control-a>", "<Left>", "<Right>", "<Up>", "<Down>",
                  "<KeyPress-c>", "<KeyPress-C>"):
            pass
        self.editor = txt

    def commit_editor(self):
        if not self.editor:
            return
        text = self.editor.get("1.0", "end-1c").strip("\n")
        self.editor.destroy()
        self.editor = None
        if self.edit_kind == "tbox":
            self.edit_ann["text"] = text
            self.push(self.edit_ann)
        elif text.strip():
            x, y = self.edit_pos
            self.push({"type": "text", "color": self.color, "lw": self.lw,
                       "fill": self.fill_var.get(), "x": x, "y": y,
                       "text": text, "fs": self.edit_fs})
        else:
            self.rebuild()
        self.top.focus_force()

    def cancel_editor(self):
        if not self.editor:
            return
        self.editor.destroy()
        self.editor = None
        self.rebuild()
        self.top.focus_force()

    # ---- Screenshot to OCR -------------------------------------------------
    def run_ocr(self):
        if self.ocr_busy or not self.sel:
            return
        self.commit_editor()
        if self.ocr_words is not None and self.ocr_for == self.sel:
            self.enter_ocr_mode()
            return
        self.ocr_busy = True
        self.ocr_btn.config(text="Reading text...", state="disabled")
        region = self.sel
        crop = self.bg.crop(region)       # read the original pixels, not the markup
        result = {}

        def work():
            result["words"], result["err"] = extract_words(crop)

        t = threading.Thread(target=work, daemon=True)
        t.start()
        self.top.after(120, lambda: self._ocr_poll(t, result, region))

    def _ocr_poll(self, thread, result, region):
        try:
            if thread.is_alive():
                self.top.after(120, lambda: self._ocr_poll(thread, result, region))
                return
            self.ocr_busy = False
            self.ocr_btn.config(text="Screenshot to OCR", state="normal")
        except tk.TclError:
            return
        if result.get("err"):
            from tkinter import messagebox
            self._dialog = True
            self.top.attributes("-topmost", False)
            messagebox.showerror("Screenshot to OCR", result["err"], parent=self.top)
            self.top.attributes("-topmost", True)
            self._dialog = False
            return
        if not result.get("words"):
            self.app.toast("No text found in the selection.")
            return
        self.ocr_words, self.ocr_for = result["words"], region
        self.enter_ocr_mode()

    def enter_ocr_mode(self):
        self.state = "ocr"
        self.sel_words, self.band, self.ocr_kind = set(), None, None
        self.show_panel(self.ocr_panel)
        self.update_cursor()
        self.update_ocr_status()
        self.update_view()
        self.ocr_render()

    def exit_ocr_mode(self):
        self.state = "edit"
        self.band = self.ocr_kind = None
        self.canvas.delete("ocrhl")
        self.show_panel(self.panel)
        self.update_cursor()
        self.update_view()

    def update_ocr_status(self):
        n = len(self.sel_words)
        if n:
            self.ocr_hint.config(text="%d word%s selected. Click Copy text." % (n, "" if n == 1 else "s"),
                                 fg="#a5d6a7")
        else:
            self.ocr_hint.config(text="Drag over the text to select it (double-click selects a line)",
                                 fg="#ffd54f")
        self.copy_text_btn.config(state="normal" if n else "disabled")

    def _wbox(self, i):
        ox, oy = self.sel[0], self.sel[1]
        x0, y0, x1, y1 = self.ocr_words[i]["box"]
        return x0 + ox, y0 + oy, x1 + ox, y1 + oy

    def _word_at(self, x, y, pad=3):
        for i in range(len(self.ocr_words)):
            x0, y0, x1, y1 = self._wbox(i)
            if x0 - pad <= x <= x1 + pad and y0 - pad <= y <= y1 + pad:
                return i
        return None

    def _nearest_word(self, x, y):
        best, best_d = 0, None
        for i in range(len(self.ocr_words)):
            x0, y0, x1, y1 = self._wbox(i)
            dx = max(x0 - x, 0, x - x1)
            dy = max(y0 - y, 0, y - y1)
            d = dx * dx + dy * dy * 4      # prefer words on the same line
            if best_d is None or d < best_d:
                best, best_d = i, d
        return best

    def ocr_press(self, e):
        i = self._word_at(e.x, e.y)
        if i is not None:
            self.ocr_kind, self.anchor, self.sel_words = "flow", i, {i}
        else:
            self.ocr_kind, self.band, self.sel_words = "rect", (e.x, e.y, e.x, e.y), set()
        self.update_ocr_status()
        self.ocr_schedule()

    def ocr_drag(self, e):
        if self.ocr_kind == "flow":
            c = self._nearest_word(e.x, e.y)
            lo, hi = sorted((self.anchor, c))
            self.sel_words = set(range(lo, hi + 1))
        elif self.ocr_kind == "rect":
            x0, y0 = self.band[0], self.band[1]
            self.band = (x0, y0, e.x, e.y)
            bx0, bx1 = sorted((x0, e.x))
            by0, by1 = sorted((y0, e.y))
            self.sel_words = set()
            for i in range(len(self.ocr_words)):
                w = self._wbox(i)
                if not (w[2] < bx0 or w[0] > bx1 or w[3] < by0 or w[1] > by1):
                    self.sel_words.add(i)
        else:
            return
        self.update_ocr_status()
        self.ocr_schedule()

    def ocr_release(self, e):
        self.ocr_kind = None
        self.band = None
        self.ocr_schedule()

    def ocr_schedule(self):
        if self._ocr_pending:
            return
        self._ocr_pending = True
        self.top.after(15, self.ocr_render)

    def ocr_render(self):
        self._ocr_pending = False
        if self.state != "ocr":
            return
        c = self.canvas
        c.delete("ocrhl")
        for i in range(len(self.ocr_words)):
            x0, y0, x1, y1 = self._wbox(i)
            if i in self.sel_words:
                c.create_rectangle(x0 - 2, y0 - 1, x1 + 2, y1 + 1, fill="#ffd600", stipple="gray50",
                                   outline="#ff9100", width=2, tags="ocrhl")
            else:
                c.create_rectangle(x0 - 2, y0 - 1, x1 + 2, y1 + 1, outline="#40c4ff", width=1,
                                   tags="ocrhl")
        if self.band:
            b = self.band
            c.create_rectangle(b[0], b[1], b[2], b[3], outline=ACCENT, dash=(4, 2), tags="ocrhl")

    def ocr_select_all(self):
        if self.state != "ocr":
            return
        self.sel_words = set(range(len(self.ocr_words)))
        self.update_ocr_status()
        self.ocr_schedule()

    def ocr_clear(self):
        self.sel_words = set()
        self.update_ocr_status()
        self.ocr_schedule()

    def selected_text(self):
        if self.keep_layout.get():
            return layout_text(self.ocr_words, self.sel_words)
        out, last = [], None
        for i in sorted(self.sel_words):
            w = self.ocr_words[i]
            if last is not None:
                out.append(" " if w["line"] == last else "\n")
            out.append(w["text"])
            last = w["line"]
        return "".join(out)

    def ocr_copy(self):
        if self.state != "ocr":
            return
        text = self.selected_text()
        if not text:
            return
        copy_text_to_clipboard(self.app.root, text)
        self.close()   # release the screen so you can switch to Notepad and paste
        self.app.toast("Text copied. Switch to Notepad and press Ctrl+V.")

    # ---- actions -----------------------------------------------------------
    def result_image(self):
        self.commit_editor()
        return self.cache.crop(self.sel).convert("RGB")

    def undo(self):
        if self.state == "ocr":
            return
        if self.editor:
            self.cancel_editor()
            return
        if self.anns:
            self.redo_stack.append(self.anns.pop())
            self.rebuild()

    def redo(self):
        if self.state == "ocr" or self.editor:
            return
        if self.redo_stack:
            self.anns.append(self.redo_stack.pop())
            self.rebuild()

    def copy(self):
        if not self.sel:
            return
        img = self.result_image()
        ok = copy_image_to_clipboard(img)
        self.close()
        self.app.toast("Copied. Press Ctrl+V to paste." if ok else "Could not copy to the clipboard.")

    def save_file(self):
        if not self.sel:
            return
        img = self.result_image()
        self._dialog = True
        self.top.attributes("-topmost", False)
        try:
            path = save_image(img, self.top)
        except Exception as e:
            path = None
            self.app.toast("Could not save: %s" % e)
        self.top.attributes("-topmost", True)
        self._dialog = False
        if path:
            self.close()
            self.app.toast("Saved  " + path)
        else:
            self.top.focus_force()

    def pin(self):
        if not self.sel:
            return
        img = self.result_image()
        x, y = self.sel[0], self.sel[1]
        self.close()
        self.app.pin(img, x, y)

    def start_long(self):
        if not self.sel or self.snip_mode:
            return
        self.commit_editor()
        region = self.sel
        self.close()
        self.app.root.after(350, lambda: self.app.start_long(region))

    def start_record(self):
        if not self.sel or self.snip_mode:
            return
        try:
            import cv2  # noqa: F401
            import numpy  # noqa: F401
        except ImportError:
            from tkinter import messagebox
            self._dialog = True
            self.top.attributes("-topmost", False)
            messagebox.showinfo("Screen recording",
                                "Screen recording needs two extra packages.\n\n"
                                "Open Command Prompt and run:\n    pip install opencv-python numpy\n\n"
                                "then start the annotator again.", parent=self.top)
            self.top.attributes("-topmost", True)
            self._dialog = False
            return
        self.commit_editor()
        region = self.sel
        if region[2] - region[0] < 16 or region[3] - region[1] < 16:
            self.app.toast("Select a bigger area to record.")
            return
        self.close()
        self.app.root.after(350, lambda: self.app.start_record(region))

    def cancel(self):
        self.close()

    def close(self):
        try:
            self.top.destroy()
        except Exception:
            pass
        self.app.overlay = None


# --------------------------------------------------------------------------
# Pinned screenshot (floats on top of everything)
# --------------------------------------------------------------------------
class Pin:
    def __init__(self, app, img, x, y):
        self.app = app
        self.img = img.convert("RGB")
        self.scale = 1.0
        self.top = tk.Toplevel(app.root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.label = tk.Label(self.top, bd=0, highlightthickness=2, highlightbackground=ACCENT)
        self.label.pack()
        self.render()
        self.top.geometry("+%d+%d" % (max(0, x - 2), max(0, y - 2)))
        self.drag = (0, 0)
        for w in (self.label,):
            w.bind("<ButtonPress-1>", self.on_press)
            w.bind("<B1-Motion>", self.on_move)
            w.bind("<MouseWheel>", self.on_wheel)
            w.bind("<Double-Button-1>", lambda e: self.close())
            w.bind("<Button-3>", self.menu)
        self.top.bind("<Escape>", lambda e: self.close())
        self.top.bind("<Control-c>", lambda e: self.copy())
        self.top.focus_force()

    def render(self):
        w, h = self.img.size
        im = self.img if self.scale == 1.0 else self.img.resize(
            (max(8, int(w * self.scale)), max(8, int(h * self.scale))), Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(im)
        self.label.config(image=self.photo)

    def on_press(self, e):
        self.drag = (e.x_root - self.top.winfo_x(), e.y_root - self.top.winfo_y())
        self.top.focus_force()

    def on_move(self, e):
        self.top.geometry("+%d+%d" % (e.x_root - self.drag[0], e.y_root - self.drag[1]))

    def on_wheel(self, e):
        self.scale = min(5.0, max(0.1, self.scale * (1.1 if e.delta > 0 else 1 / 1.1)))
        self.render()

    def menu(self, e):
        m = tk.Menu(self.top, tearoff=0)
        m.add_command(label="Copy", command=self.copy)
        m.add_command(label="Save as...", command=self.save)
        m.add_command(label="Reset size", command=self.reset)
        m.add_separator()
        m.add_command(label="Close", command=self.close)
        m.tk_popup(e.x_root, e.y_root)

    def reset(self):
        self.scale = 1.0
        self.render()

    def copy(self):
        ok = copy_image_to_clipboard(self.img)
        self.app.toast("Copied. Press Ctrl+V to paste." if ok else "Could not copy to the clipboard.")

    def save(self):
        self.top.attributes("-topmost", False)
        path = save_image(self.img, self.top)
        self.top.attributes("-topmost", True)
        if path:
            self.app.toast("Saved  " + path)

    def close(self):
        try:
            self.top.destroy()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Long (scrolling) screenshot
# --------------------------------------------------------------------------
def _rows(img):
    w, h = img.size
    cw = w - 24 if w > 200 else w          # ignore the scrollbar on the right
    g = img.convert("L").crop((0, 0, cw, h))
    data = g.tobytes()
    return [data[i * cw:(i + 1) * cw] for i in range(h)]


def _find_shift(prev, cur):
    """How many pixel rows the page moved up between two frames (0 = same, None = no match)."""
    if prev == cur:
        return 0
    h = len(prev)
    for d in range(1, h - max(8, h // 6)):
        if prev[d:] == cur[:h - d]:
            return d
    return None


class LongShot:
    """Scrolls the page under the selected area, grabs frames and stitches them."""

    def __init__(self, app, region):
        self.app, self.region = app, region
        self.stop = False
        self.cancelled = False
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()
        x0, y0, x1, y1 = region
        self.win = tk.Toplevel(app.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        fr = tk.Frame(self.win, bg="#222222", padx=12, pady=10, highlightthickness=2,
                      highlightbackground=ACCENT)
        fr.pack()
        self.msg = tk.Label(fr, text="Scrolling the page...\nScroll it yourself too if needed.",
                            bg="#222222", fg="white", font=(UI_FONT, 10), justify="left")
        self.msg.pack(anchor="w")
        row = tk.Frame(fr, bg="#222222")
        row.pack(pady=(8, 0))
        tk.Button(row, text="\u2713 Done", command=self.finish, bg="#2e7d32", fg="white", relief="flat",
                  padx=14, pady=3, font=(UI_FONT, 10, "bold")).pack(side="left", padx=3)
        tk.Button(row, text="\u2715 Cancel", command=self.cancel, bg="#8e2424", fg="white", relief="flat",
                  padx=14, pady=3, font=(UI_FONT, 10, "bold")).pack(side="left", padx=3)
        self.win.update_idletasks()
        ww, wh = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        if sw - x1 >= ww + 12:
            px, py = x1 + 10, y0
        elif x0 >= ww + 12:
            px, py = x0 - ww - 10, y0
        elif sh - y1 >= wh + 12:
            px, py = x0, y1 + 10
        elif y0 >= wh + 12:
            px, py = x0, y0 - wh - 10
        else:
            px, py = sw - ww - 20, 20
        self.win.geometry("+%d+%d" % (max(0, px), max(0, py)))
        self.win.update()
        try:  # keep this little window out of the captured frames
            hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id())
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)
        except Exception:
            pass
        self.win.bind("<Escape>", lambda e: self.cancel())
        threading.Thread(target=self.run, daemon=True).start()

    def finish(self):
        self.stop = True

    def cancel(self):
        self.cancelled = True
        self.stop = True

    def run(self):
        x0, y0, x1, y1 = self.region
        w, h = x1 - x0, y1 - y0
        u32 = ctypes.windll.user32
        parts, result = [], None
        try:
            first = ImageGrab.grab(bbox=self.region).convert("RGB")
            prev_img, prev_rows = first, _rows(first)
            parts.append(first)
            same = miss = 0
            u32.SetCursorPos((x0 + x1) // 2, (y0 + y1) // 2)
            while not self.stop and len(parts) < 120:
                u32.mouse_event(0x0800, 0, 0, -360, 0)    # wheel down
                time.sleep(0.55)
                cur = ImageGrab.grab(bbox=self.region).convert("RGB")
                rows = _rows(cur)
                d = _find_shift(prev_rows, rows)
                if d == 0:
                    same += 1
                    if same >= 2:
                        break
                elif d is None:
                    miss += 1
                    if miss >= 4:
                        break
                else:
                    same = miss = 0
                    parts.append(cur.crop((0, h - d, w, h)))
                    prev_img, prev_rows = cur, rows
            if not self.cancelled and len(parts) > 1:
                total = sum(p.height for p in parts)
                result = Image.new("RGB", (w, total))
                y = 0
                for p in parts:
                    result.paste(p, (0, y))
                    y += p.height
        except Exception:
            result = None
        self.app.q.put(("long_done", result, self.cancelled, self))


class LongView:
    def __init__(self, app, img):
        self.app, self.img = app, img
        sw, sh = app.root.winfo_screenwidth(), app.root.winfo_screenheight()
        self.top = tk.Toplevel(app.root)
        self.top.title("Long screenshot (%d x %d)" % img.size)
        self.top.attributes("-topmost", True)
        bar = tk.Frame(self.top, bg="#222222", padx=8, pady=6)
        bar.pack(fill="x")
        for text, cmd, color in (("\u2713 Copy", self.copy, "#2e7d32"), ("Save", self.save, "#333333"),
                                 ("Close", self.top.destroy, "#8e2424")):
            tk.Button(bar, text=text, command=cmd, bg=color, fg="white", relief="flat", padx=14,
                      pady=3, font=(UI_FONT, 10, "bold")).pack(side="left", padx=3)
        scale = min(1.0, (sw * 0.7) / img.width, 16000.0 / img.height)
        disp = img if scale == 1.0 else img.resize((max(1, int(img.width * scale)),
                                                    max(1, int(img.height * scale))), Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(disp)
        holder = tk.Frame(self.top)
        holder.pack(fill="both", expand=True)
        ch = min(disp.height, int(sh * 0.7))
        self.canvas = tk.Canvas(holder, width=disp.width, height=ch, highlightthickness=0,
                                scrollregion=(0, 0, disp.width, disp.height))
        sb = tk.Scrollbar(holder, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.bind("<MouseWheel>", lambda e: self.canvas.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.top.update_idletasks()
        w, h = self.top.winfo_reqwidth(), self.top.winfo_reqheight()
        self.top.geometry("+%d+%d" % (max(0, (sw - w) // 2), max(0, (sh - h) // 3)))
        self.top.focus_force()

    def copy(self):
        ok = copy_image_to_clipboard(self.img)
        self.app.toast("Copied. Press Ctrl+V to paste." if ok else "Could not copy to the clipboard.")

    def save(self):
        self.top.attributes("-topmost", False)
        path = save_image(self.img, self.top)
        self.top.attributes("-topmost", True)
        if path:
            self.app.toast("Saved  " + path)


# --------------------------------------------------------------------------
# Main app (small status window + background watchers)
# --------------------------------------------------------------------------
class App:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Screenshot Annotator")
        self.root.geometry("480x470")
        self.root.resizable(False, False)
        self.status = tk.Label(self.root, text="Starting...", font=(UI_FONT, 11, "bold"),
                               wraplength=440, justify="left")
        self.status.pack(padx=16, pady=(16, 6), anchor="w")
        tk.Label(self.root, font=(UI_FONT, 9), fg="#444444", wraplength=440, justify="left",
                 text="1. Press %s (or Win+Shift+S). Hover a window and click, or drag an area.\n"
                      "2. Resize / move the selection, then pick a tool: box, arrow, text, mosaic, numbers...\n"
                      "3. Click Copy (or press Enter / double-click), then paste with Ctrl+V.\n"
                      "Also: Pin, Screenshot to OCR, Long screenshot, Record (area + pause), Save.\n"
                      "While choosing the area: Shift switches the color format, C copies the color,\n"
                      "arrow keys move the cursor by 1 pixel. Right-click or Esc cancels." % HOTKEY_LABEL
                 ).pack(padx=16, anchor="w")
        box = tk.LabelFrame(self.root, text=" Phone mirror (Ctrl+Shift+M) ", font=(UI_FONT, 9, "bold"),
                            padx=10, pady=6)
        box.pack(fill="x", padx=16, pady=(10, 0))
        self.phone_status = tk.Label(box, text="Checking for a phone...", font=(UI_FONT, 9, "bold"),
                                     wraplength=420, justify="left", anchor="w")
        self.phone_status.pack(fill="x")
        tk.Label(box, font=(UI_FONT, 8), fg="#555555", wraplength=420, justify="left", anchor="w",
                 text="Phone: Settings > About > tap Build number 7 times, then Developer options > "
                      "USB debugging ON. Plug in the USB cable and tap Allow on the phone."
                 ).pack(fill="x", pady=(2, 4))
        prow = tk.Frame(box)
        prow.pack(fill="x")
        self.phone_btn = tk.Button(prow, text="Mirror phone now", command=self.phone_now, padx=10)
        self.phone_btn.pack(side="left")
        self.phone_auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(prow, text="Open automatically when a phone is plugged in",
                       variable=self.phone_auto_var, command=self.phone_auto_changed,
                       font=(UI_FONT, 9)).pack(side="left", padx=10)
        tk.Button(self.root, text="Quit", width=10, command=self.quit).pack(pady=12)
        self.root.protocol("WM_DELETE_WINDOW", self.root.iconify)
        self.q = queue.Queue()
        self.overlay = None
        self.long_session = None
        self.recorder = None
        self.phone_watch = True          # read by the watcher thread
        self.phone_auto = True
        self.phones = {}                 # serial -> scrcpy process
        self.phone_started = {}          # serial -> start time
        self.phone_seen = set()          # phones that were already plugged in / opened
        self.phone_warned = set()
        self.phone_ready = {}            # serial -> model, for phones ready right now
        self.phone_dl_busy = False
        threading.Thread(target=phone_watcher, args=(self,), daemon=True).start()
        threading.Thread(target=background_watchers, args=(self.q,), daemon=True).start()
        self.root.after(100, self.poll)
        self.root.after(3000, self.root.iconify)

    def poll(self):
        try:
            while True:
                m = self.q.get_nowait()
                if isinstance(m, tuple):
                    if m[0] == "long_done":
                        self.long_done(*m[1:])
                    elif m[0] == "phone_devices":
                        self.on_devices(m[1])
                    elif m[0] == "phone_dl":
                        self.on_download_done(m[1], m[2])
                    elif m[0] == "phone_exit":
                        self.on_phone_exit(*m[1:])
                elif m == "ready":
                    self.status.config(text="Running. Press %s to capture." % HOTKEY_LABEL, fg="#2e7d32")
                elif m == "hotkey_failed":
                    self.info_note("%s is used by another app, so use Win+Shift+S instead." % HOTKEY_LABEL)
                elif m == "capture":
                    self.start_capture()
                elif m == "phone":
                    self.phone_now()
                elif m == "clip":
                    self.try_snip(8)
        except queue.Empty:
            pass
        self.root.after(80, self.poll)

    def info_note(self, text):
        self.status.config(text=self.status.cget("text") + "\n" + text)

    def try_snip(self, attempts):
        if self.overlay or self.long_session or self.recorder:
            return
        img = None
        try:
            img = ImageGrab.grabclipboard()
        except Exception:
            img = None
        if isinstance(img, Image.Image):
            STATE["armed_until"] = 0.0
            self.overlay = Capture(self, None, snip=img)
        elif attempts > 0:
            self.root.after(150, lambda: self.try_snip(attempts - 1))

    def start_capture(self):
        if self.overlay or self.long_session or self.recorder:
            return
        if self.root.state() == "normal":
            self.root.iconify()
            self.root.after(450, self.do_capture)
        else:
            self.do_capture()

    def do_capture(self):
        if self.overlay:
            return
        shot = ImageGrab.grab()
        wins = list_windows()
        self.overlay = Capture(self, shot, wins=wins)

    def pin(self, img, x, y):
        Pin(self, img, x, y)

    def start_long(self, region):
        self.long_session = LongShot(self, region)

    def start_record(self, region):
        try:
            self.recorder = RecordBar(self, region)
        except Exception as e:
            self.recorder = None
            self.toast("Could not start recording: %s" % e)

    def long_done(self, img, cancelled, session):
        try:
            session.win.destroy()
        except Exception:
            pass
        self.long_session = None
        if cancelled:
            return
        if img is None:
            self.toast("Nothing to stitch. Pick an area that scrolls, e.g. a web page.")
            return
        LongView(self, img)

    # ---- phone mirroring ---------------------------------------------------
    def phone_auto_changed(self):
        self.phone_auto = self.phone_auto_var.get()

    def on_devices(self, devs):
        if devs is None:
            self.phone_ready = {}
            self.phone_status.config(text="Phone mirroring needs scrcpy (free, about 30 MB).", fg="#c62828")
            self.phone_btn.config(text="Download scrcpy")
            return
        self.phone_btn.config(text="Mirror phone now")
        ready = {sn: v[1] for sn, v in devs.items() if v[0] == "device"}
        self.phone_ready = ready
        for sn, (st, model) in devs.items():
            if st == "unauthorized" and sn not in self.phone_warned:
                self.phone_warned.add(sn)
                self.toast("Unlock your phone and tap 'Allow USB debugging'.")
        self.phone_warned &= set(devs)
        self.phone_seen &= set(ready)
        for sn, model in ready.items():
            if sn not in self.phone_seen:
                self.phone_seen.add(sn)
                if self.phone_auto and sn not in self.phones:
                    self.start_phone(sn, model)
        if ready:
            self.phone_status.config(text="Phone connected: " + ", ".join(ready.values()), fg="#2e7d32")
        elif any(v[0] == "unauthorized" for v in devs.values()):
            self.phone_status.config(text="Phone found. Tap 'Allow USB debugging' on the phone.", fg="#ef6c00")
        else:
            self.phone_status.config(text="No phone detected. Plug it in with USB.", fg="#444444")

    def phone_now(self):
        if find_phone_tools()[0] is None:
            self.start_download()
            return
        if not self.phone_ready:
            self.toast("No phone found. Check the USB cable and that USB debugging is ON.")
            return
        for sn, model in self.phone_ready.items():
            if sn not in self.phones:
                self.start_phone(sn, model)

    def start_download(self):
        if self.phone_dl_busy:
            return
        from tkinter import messagebox
        self.root.deiconify()
        if not messagebox.askyesno("Phone mirroring",
                                   "Phone mirroring uses scrcpy, a free open-source tool (about 30 MB).\n\n"
                                   "Download it now from GitHub?", parent=self.root):
            return
        self.phone_dl_busy = True
        self.phone_status.config(text="Downloading scrcpy... please wait", fg="#ef6c00")
        threading.Thread(target=lambda: self.q.put(("phone_dl",) + download_scrcpy()), daemon=True).start()

    def on_download_done(self, ok, msg):
        self.phone_dl_busy = False
        if ok:
            self.toast(msg + " Plug in your phone (USB debugging ON).")
        else:
            from tkinter import messagebox
            self.root.deiconify()
            messagebox.showerror("Phone mirroring", msg, parent=self.root)

    def start_phone(self, serial, model=None):
        pr = self.phones.get(serial)
        if pr is not None and pr.poll() is None:
            return
        scrcpy, adb = find_phone_tools()
        if not scrcpy:
            return
        env = os.environ.copy()
        env["ADB"] = adb
        args = [scrcpy, "-s", serial, "--window-title", "Phone - %s" % (model or serial),
                "--stay-awake", "--max-size", "1600", "--max-fps", "60"]
        try:
            proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, errors="replace",
                                    creationflags=0x08000000)
        except Exception as e:
            self.toast("Could not start scrcpy: %s" % e)
            return
        self.phones[serial] = proc
        self.phone_started[serial] = time.time()

        def watch():
            tail = []
            for line in proc.stdout:
                tail = (tail + [line.rstrip()])[-12:]
            self.q.put(("phone_exit", serial, proc.wait(), "\n".join(tail)))

        threading.Thread(target=watch, daemon=True).start()
        self.toast("Mirroring %s" % (model or serial))

    def on_phone_exit(self, serial, code, tail):
        self.phones.pop(serial, None)
        ran = time.time() - self.phone_started.pop(serial, 0)
        if code != 0 and ran < 10 and tail:      # failed at start-up (not just unplugged / closed)
            from tkinter import messagebox
            self.root.deiconify()
            messagebox.showerror("Phone mirroring", "scrcpy stopped:\n\n" + tail, parent=self.root)

    def toast(self, msg):
        t = tk.Toplevel(self.root)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        tk.Label(t, text=msg, bg="#222222", fg="white", padx=14, pady=8,
                 font=(UI_FONT, 10)).pack()
        t.update_idletasks()
        sw, sh = t.winfo_screenwidth(), t.winfo_screenheight()
        t.geometry("+%d+%d" % (max(0, sw - t.winfo_width() - 24), sh - t.winfo_height() - 70))
        t.after(2500, t.destroy)

    def quit(self):
        for pr in list(self.phones.values()):
            try:
                pr.terminate()
            except Exception:
                pass
        self.root.destroy()
        os._exit(0)


def main():
    if not sys.platform.startswith("win"):
        print("This app is for Windows.")
        return
    import ctypes.wintypes  # noqa: F401  (used for cursor nudging)
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    App().root.mainloop()


if __name__ == "__main__":
    main()

# Screenshot Annotator (Windows) - Feishu / Lark style

Press **Ctrl+Shift+A**, hover a window and click (or drag any area), mark it up, copy it. Nothing is saved to your PC unless you click "Save".

## Install (one time)
1. Install Python 3.9 or newer from python.org. Tick "Add python.exe to PATH".
2. In Command Prompt run: `pip install pillow`
   For screen recording also run: `pip install opencv-python numpy`
3. Double-click `annotator.pyw`. A small window says "Running" and minimizes itself.
   If you used the old version, close it first (open it from the taskbar and click Quit).

## Capture
- **Ctrl+Shift+A**: the screen freezes.
  - Hover a window: it is outlined. Click to select the whole window.
  - Or drag to select any area. A live "width x height" label follows the selection.
  - A magnifier shows the pixel under the cursor with its color. **Shift** switches RGB / HEX, **C** copies the color.
  - Arrow keys move the cursor 1 pixel at a time.
- **Win+Shift+S** still works: the Windows snip opens in the same editor.
- After selecting, drag the 8 handles to resize, or drag inside to move the area.
- Right-click goes back one step (editing -> choose area -> close). **Esc** closes.

## Tools (toolbar appears next to the selection)
| Tool | What it does |
|------|--------------|
| Box / Oval | Outline, with optional Fill |
| Arrow / Line | Straight lines |
| Pen / Marker | Freehand / see-through highlighter |
| Text | Click, type, Enter (Shift+Enter = new line) |
| Text box | Drag a rectangle, type, Enter |
| Mosaic | Pixelate a rectangle (hide private info) |
| Mosaic brush | Pixelate by painting over it |
| Number | Click to drop 1, 2, 3... markers |

Color swatches, "Size" and "Text size" sliders appear when a tool is active. Click the active tool again to deselect it (then you can move the area).

## Actions
- **Copy** (or Enter, Ctrl+C, double-click inside the area): copies the picture. Paste with Ctrl+V anywhere.
- **Save** (Ctrl+S): choose a file name and PNG/JPG. Opens in `Pictures\Annotated Screenshots`.
- **Pin**: floats the picture on top of all windows. Drag to move, mouse wheel to resize, right-click for Copy / Save / Close, double-click or Esc to close.
- **Undo / Redo**: Ctrl+Z / Ctrl+Y.
- **Screenshot to OCR**: turns the selected area into selectable text.
  - Every word it finds gets a thin blue outline. Drag over text to select it (yellow). Double-click a word to select its line. Dragging on empty space draws a selection rectangle.
  - **Copy text**, **Select all**, **Clear**, **Back to editing**.
  - **Keep layout** (on by default): the copied text keeps the look of the picture - centered text stays centered, indents are kept, and gaps between blocks become blank lines. Untick it for plain text.
- **Long screenshot**: select the scrolling part of a page (e.g. a browser window), click Long screenshot. It scrolls the page for you and stitches the frames. Click Done any time (it also stops at the end of the page). A preview opens where you can Copy or Save.

- **Record** (red button): select the area you want to record, click Record. A red frame marks the area and a small bar appears with a timer, **Pause / Resume**, **Stop & save** and **Discard**. Paused time is not in the video. Saves as .mp4 (default folder `Videos\Screen Recordings`). The mouse pointer is drawn in the video, and a ring shows when you hold the left button.

## Phone mirror (Android, like Vysor)
Shows your phone screen live on the PC, and you can click / type on it with the mouse and keyboard. Rotation and screen changes follow automatically.
1. On the phone: Settings > About phone > tap **Build number** 7 times. Then Settings > Developer options > turn **USB debugging** ON.
2. First time only: in the app window click **Download scrcpy** (free, ~30 MB, includes adb). Or unzip scrcpy yourself into a folder named `scrcpy` next to `annotator.pyw`.
3. Plug in the USB cable and tap **Allow USB debugging** on the phone. The phone window opens by itself (untick "Open automatically" to stop that). **Ctrl+Shift+M** or **Mirror phone now** opens it manually.
- The phone window is a normal window, so **Ctrl+Shift+A** can capture it, annotate it, OCR it or record it.
- Close the phone window to stop mirroring. Unplug/replug the phone to open it again automatically.
- Android 5.0 or newer. Sound is also sent to the PC on Android 11+.

## OCR requirements
It uses the text recognition built into Windows 10/11, so nothing extra is needed. It reads the languages installed in Windows (Settings > Time & language > Language & region). If it is not available, it tries Tesseract (`pip install pytesseract` plus the program from https://github.com/UB-Mannheim/tesseract/wiki).

## Start with Windows
Press Win+R, type `shell:startup`, and put a shortcut to `annotator.pyw` in that folder.

## Notes
- If Windows shows its own Snipping Tool editor after a Win+Shift+S snip, you can close it. The annotator opens by itself. Long screenshot and window-snapping need Ctrl+Shift+A mode (a Win+Shift+S snip has no screen behind it).
- Long screenshot works best on pages that scroll with the mouse wheel and have no sticky headers inside the selected area. If stitching stops early, select just the scrolling part of the page.
- If a VLC video shows up black, in VLC open Tools > Preferences > Video, set Output to "DirectX (DirectDraw) video output", then restart VLC.
- Ctrl+Shift+M (phone mirror) and Ctrl+Shift+A are optional. If another program uses it, use Win+Shift+S instead.

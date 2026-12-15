import ctypes
import sys
from pathlib import Path

import webview

from navdesk import APP_NAME
from navdesk.api import DesktopApi
from navdesk.floating import FloatingWindow


def main():
    bundle = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    if sys.platform == "win32":
        app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        app_id.argtypes = [ctypes.c_wchar_p]
        app_id("RosTestTools.Desktop")
    api = DesktopApi(bundle=bundle)
    window = webview.create_window(
        APP_NAME, url=str(bundle / "web" / "index.html"), js_api=api,
        width=1280, height=860, min_size=(920, 640), background_color="#f5f7f9", text_select=True,
    )
    api._window = window
    api._floating = FloatingWindow(api, window)
    window.events.closing += api._on_closing
    webview.start(gui="edgechromium", debug="--debug" in sys.argv, private_mode=True,
                  icon=str(bundle / "assets" / "app-icon.ico"))


if __name__ == "__main__":
    main()

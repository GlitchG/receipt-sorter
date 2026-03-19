"""
main.py — native macOS app entry point.
Starts Flask in a background thread, then opens a pywebview window.
"""
import threading
import time
import webview
from app import app

def start_flask():
    app.run(port=5055, debug=False, use_reloader=False)

if __name__ == "__main__":
    # Start Flask in background thread
    t = threading.Thread(target=start_flask, daemon=True)
    t.start()

    # Give Flask a moment to bind
    time.sleep(1.2)

    # Open native window
    window = webview.create_window(
        title="Receipt Sorter",
        url="http://localhost:5055",
        width=920,
        height=760,
        min_size=(700, 560),
        resizable=True,
        shadow=True,
    )
    webview.start(gui="cocoa")

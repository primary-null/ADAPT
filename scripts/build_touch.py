"""Build the auditable on-device two-finger touch (AdaptTouch) the way build_ui_bridge.py builds the screen reader."""
from build_ui_bridge import build

if __name__ == "__main__":
    build("touch", "AdaptTouch", "org.adaptadb.touch.AdaptTouch", "adapt-touch.jar")

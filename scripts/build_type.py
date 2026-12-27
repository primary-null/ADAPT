"""Build the on-device Unicode paste and key helper (AdaptType)."""

from build_ui_bridge import build

if __name__ == "__main__":
    build("type", "AdaptType", "org.adaptadb.type.AdaptType", "adapt-type.jar")

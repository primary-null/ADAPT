"""Build the auditable on-device attestation helper (AdaptAttest) the way build_ui_bridge.py builds the screen reader."""
from build_ui_bridge import build

if __name__ == "__main__":
    build("attest", "AdaptAttest", "org.adaptadb.attest.AdaptAttest", "adapt-attest.jar")

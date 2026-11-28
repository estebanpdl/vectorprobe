"""The Streamlit entry script and its application assets."""

from pathlib import Path


# Streamlit checks for legacy pages beside the entry script before navigation.
# A dedicated directory keeps pages left by older installations out of discovery.
APP_DIR = Path(__file__).resolve().parent

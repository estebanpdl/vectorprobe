"""Local study reader entry point for Streamlit."""

from pathlib import Path
import sys

import streamlit as st

from vectorprobe.app.data import ExportError, load_study
from vectorprobe.app.pages import coverage, read


st.set_page_config(page_title="Vectorprobe", layout="wide")
st.html(Path(__file__).parent / "theme" / "reading.css")
if len(sys.argv) != 2:
    st.info("Open a study with `vectorprobe app STUDY_FOLDER`.")
    st.stop()

try:
    study = load_study(Path(sys.argv[1]))
except ExportError as exc:
    st.error("The study exports could not be loaded.")
    st.text(str(exc))
    st.stop()
if not study.campaigns:
    st.info("No paired Parquet exports found under this study’s exports folder.")
    st.stop()

st.sidebar.text(study.study_id or Path(sys.argv[1]).name)
navigation = st.navigation([
    st.Page(lambda: read.show(study), title="Read", url_path="read", default=True),
    st.Page(lambda: coverage.show(study), title="Coverage", url_path="coverage"),
])
navigation.run()

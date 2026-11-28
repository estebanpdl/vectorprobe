"""Local study reader entry point for Streamlit."""

from pathlib import Path
import sys

import streamlit as st

from vectorprobe.app.data import ExportError, load_study
from vectorprobe.app.pages import coverage, read, sources
from vectorprobe.app.presentation import counts_line, secondary_text


def show_reader() -> None:
    st.set_page_config(page_title="Vectorprobe", layout="wide", initial_sidebar_state="expanded")
    st.html(Path(__file__).parent / "theme" / "reading.css")

    study_path = Path(sys.argv[1]) if len(sys.argv) == 2 else None
    if study_path is None or not study_path.is_dir():
        st.title("Vectorprobe")
        counts_line(None)
        st.info("No study selected. Open a study folder with `vectorprobe app STUDY_FOLDER`.")
        return

    loading = st.empty()
    try:
        with loading.container():
            counts_line(None, key="study-counts-loading")
            with st.spinner("Reading the study exports…"):
                study = load_study(study_path)
    except ExportError as exc:
        loading.empty()
        st.title("Vectorprobe")
        counts_line(None)
        st.error("This study's exports can't be read.")
        st.code(str(exc), language=None, wrap_lines=True)
        if st.button("Reload"):
            st.rerun()
        return
    loading.empty()

    if not study.takes:
        st.title("Vectorprobe")
        counts_line(study)
        if study.campaigns:
            st.info("The paired exports contain no cells.")
        else:
            st.info("No paired Parquet exports found under this study’s exports folder.")
        return

    read_page = st.Page(lambda: read.show(study, show_not_sent), title="Read", default=True)

    def open_cell(params: dict[str, str]) -> None:
        st.switch_page(read_page, query_params=params)

    sources_page = st.Page(lambda: sources.show(study, open_cell), title="Sources", url_path="sources")
    coverage_page = st.Page(lambda: coverage.show(study, open_cell, show_not_sent), title="Coverage", url_path="coverage")
    page = st.navigation([read_page, sources_page, coverage_page], position="hidden")
    st.sidebar.page_link(read_page, label="Read")
    st.sidebar.page_link(sources_page, label="Sources")
    st.sidebar.page_link(coverage_page, label="Coverage")
    st.sidebar.header("Study")
    st.sidebar.text(study.study_id or study_path.name)
    with st.sidebar:
        secondary_text(f"Schema 4 · {len(study.campaigns):,} campaign exports")
    show_not_sent = st.sidebar.toggle("Show cells that were not sent", value=True)
    page.run()
    with st.sidebar:
        secondary_text("Local, read-only view of paired Parquet exports.")


if __name__ == "__main__":
    show_reader()

"""Read view entry point."""

import streamlit as st


def show(study):
    st.title("Read")
    st.text(f"{len(study.takes):,} study coordinates")

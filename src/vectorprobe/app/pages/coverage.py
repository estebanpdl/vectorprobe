"""Coverage view entry point."""

import streamlit as st


def show(study):
    st.title("Coverage")
    st.text(f"{len(study.campaigns):,} campaign exports")

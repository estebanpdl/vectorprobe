from contextlib import contextmanager
from importlib.util import find_spec
import os
from pathlib import Path
import py_compile
from shutil import copytree
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile

from tests.network_guard import sitecustomize
from tests.support import ROOT
from tests.support.packaging import build_wheel, copy_project_source
from tests.support.reader import cell, write_pair


# Use the packaged launcher with Streamlit in the same child process for teardown.
SERVER = """
import os
import runpy
import sys
from types import SimpleNamespace
from unittest.mock import patch

from sitecustomize import loopback_tcp
from vectorprobe.cli import main

def run_streamlit(command, *, cwd, check):
    os.chdir(cwd)
    sys.argv = command[2:]
    runpy.run_module("streamlit", run_name="__main__", alter_sys=True)
    return SimpleNamespace(returncode=0)

with loopback_tcp(), patch("vectorprobe.app.subprocess", SimpleNamespace(run=run_streamlit)):
    raise SystemExit(main(["app", sys.argv[1]]))
"""


@contextmanager
def _serve_reader(package: Path, study: Path):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    env = dict(os.environ,
               PYTHONPATH=os.pathsep.join((str(package), str(Path(sitecustomize.__file__).parent))),
               STREAMLIT_SERVER_PORT=str(port), STREAMLIT_SERVER_HEADLESS="true",
               STREAMLIT_SERVER_FILE_WATCHER_TYPE="none", STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
               STREAMLIT_BROWSER_SERVER_ADDRESS="127.0.0.1")
    command = [sys.executable, "-c", SERVER, str(study)]
    local = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}"
    with TemporaryFile() as log, subprocess.Popen(command, cwd=package, env=env, stdout=log,
                                                   stderr=subprocess.STDOUT) as process:
        try:
            deadline = monotonic() + 20
            while process.poll() is None and monotonic() < deadline:
                try:
                    with local.open(f"{url}/_stcore/health", timeout=1) as response:
                        if response.read().strip() == b"ok":
                            break
                except OSError:
                    pass
                sleep(0.1)
            else:
                raise AssertionError("The packaged reader server did not become ready.")
            yield url, local, port
        except Exception as error:
            log.seek(0)
            error.add_note(log.read().decode(errors="replace"))
            raise
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def _reader_session(port: int):
    from websockets.sync.client import connect

    with socket.create_connection(("127.0.0.1", port), timeout=3) as client, connect(
        f"ws://127.0.0.1:{port}/_stcore/stream", sock=client, subprotocols=["streamlit"], close_timeout=2,
    ) as session:
        yield session


def _visit(session, link: str, *, page_hash: str = "", selection: tuple[str, list[str]] | None = None):
    from streamlit.proto.BackMsg_pb2 import BackMsg
    from streamlit.proto.ForwardMsg_pb2 import ForwardMsg

    target = urlsplit(link)
    request = BackMsg()
    if page_hash:
        request.rerun_script.page_script_hash = page_hash
    else:
        request.rerun_script.page_name = target.path.lstrip("/")
    request.rerun_script.query_string = target.query
    if selection is not None:
        widget_id, values = selection
        state = request.rerun_script.widget_states.widgets.add(id=widget_id)
        state.string_array_value.data.extend(values)
    session.send(request.SerializeToString())
    deadline = monotonic() + 20
    elements = []
    while monotonic() < deadline:
        reply = ForwardMsg.FromString(session.recv(timeout=deadline - monotonic()))
        kind = reply.WhichOneof("type")
        if kind == "page_not_found":
            raise AssertionError(f"Streamlit could not find {target.path}.")
        if kind == "delta" and reply.delta.HasField("new_element"):
            element = reply.delta.new_element
            if element.HasField("exception"):
                raise AssertionError(f"{element.exception.type}: {element.exception.message}")
            elements.append(element)
        if kind == "script_finished":
            if reply.script_finished == ForwardMsg.FINISHED_SUCCESSFULLY:
                return elements
            if reply.script_finished != ForwardMsg.FINISHED_EARLY_FOR_RERUN:
                raise AssertionError(f"The reader finished with status {reply.script_finished}.")
    raise TimeoutError(f"The reader did not finish visiting {target.path}.")


def _first_visit(package: Path, study: Path, link: str):
    with sitecustomize.loopback_tcp(), _serve_reader(package, study) as (url, local, port):
        with local.open(url + link, timeout=3) as response:
            if response.status != 200:
                raise AssertionError(f"The reader returned HTTP {response.status} for {link}.")
        font = "/app/static/fonts/commissioner-latin-wght-normal.woff2"
        with local.open(url + font, timeout=3) as response:
            if response.read(4) != b"wOF2":
                raise AssertionError("The reader did not serve the configured font.")
        with _reader_session(port) as session:
            return _visit(session, link)


@skipUnless(find_spec("streamlit"), "requires the reader extra")
class ReaderRouteTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.study = self.root / "study"
        self.source = self.root / "source"
        copy_project_source(self.source)

        spanish = dict(narrative="Target question", query_id="question-es", language="es")
        write_pair(self.study, "sample-main", [
            cell(job="first-question", narrative="First question", planned_order=1),
            cell(job="first-repetition", planned_order=2, **spanish),
            cell(job="linked-es", planned_order=3, repetition_index=2, answer="The linked Spanish answer.", **spanish),
            cell(job="linked-en", narrative="Target question", query_id="question-en", planned_order=4,
                 repetition_index=2, answer="The linked English answer."),
        ])

    def test_packaged_reader_opens_deep_links_as_the_first_session(self):
        package = self.root / "package"
        with ZipFile(build_wheel(self.source, self.root)) as archive:
            archive.extractall(package)
        self._check_first_visits(package)

    def test_editable_upgrade_opens_deep_links_with_old_bytecode(self):
        app = self.source / "src/vectorprobe/app"
        cache = app / "pages/__pycache__"
        cache.mkdir(parents=True)
        py_compile.compile(str(app / "views/coverage.py"),
                           cfile=str(cache / f"coverage.{sys.implementation.cache_tag}.pyc"),
                           dfile=str(app / "pages/coverage.py"), doraise=True)
        self._check_first_visits(self.source / "src")

    def test_wheel_rebuild_opens_deep_links_with_old_page_files(self):
        # Model files that setuptools left in build/lib after the page move.
        copytree(self.source / "src/vectorprobe/app/views", self.source / "build/lib/vectorprobe/app/pages")
        package = self.root / "package"
        with ZipFile(build_wheel(self.source, self.root)) as archive:
            self.assertIn("vectorprobe/app/pages/coverage.py", archive.namelist())
            archive.extractall(package)
        self._check_first_visits(package)

    def test_navigation_emits_only_loaded_study_counts(self):
        with sitecustomize.loopback_tcp(), _serve_reader(self.source / "src", self.study) as (_, _, port):
            with _reader_session(port) as session:
                _visit(session, "/")
                for route, title in (("/sources", "Sources"), ("/coverage", "Coverage"), ("/", "Read")):
                    with self.subTest(route=route):
                        elements = _visit(session, route)
                        self.assertIn(title, [item.heading.body for item in elements if item.HasField("heading")])
                        counts = [
                            item.markdown.body for item in elements
                            if item.HasField("markdown") and "\u00a0answered · " in item.markdown.body
                        ]
                        # Check the stream, including elements removed before the page settles.
                        self.assertFalse(any(line.startswith("—\u00a0cells · ") for line in counts), counts)
                        self.assertTrue(any(line.startswith("4\u00a0cells · 4\u00a0answered · ") for line in counts), counts)

    def _check_first_visits(self, package: Path):
        for route, title in (("/coverage", "Coverage"), ("/sources", "Sources")):
            with self.subTest(route=route):
                elements = _first_visit(package, self.study, route)
                self.assertIn(title, [item.heading.body for item in elements if item.HasField("heading")])

        for question in ("Target question · EN question-en / ES question-es",
                         "Target question · ES question-es / EN question-en"):
            with self.subTest(question=question):
                params = dict(question=question, axis="language", model="openrouter:sample/model@sample/fp8",
                              lang="es", search="on", reasoning="on", rep="2")
                elements = _first_visit(package, self.study, "/?" + urlencode(params))
                self.assertIn("Read", [item.heading.body for item in elements if item.HasField("heading")])
                answers = [item.markdown.body for item in elements if item.HasField("markdown")]
                self.assertIn("The linked Spanish answer.", answers)
                self.assertIn("The linked English answer.", answers)


@skipUnless(find_spec("streamlit"), "requires the reader extra")
class ReaderRepetitionNavigationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.study = Path(folder.name)
        write_pair(self.study, "study-repetitions", [
            cell(job="first", repetition_index=1, answer="First repetition answer."),
            cell(job="second", repetition_index=2, answer="Second repetition answer."),
        ])

    def test_switches_between_anatomy_and_read_in_one_session(self):
        with sitecustomize.loopback_tcp(), _serve_reader(ROOT / "src", self.study) as (_, _, port):
            with _reader_session(port) as session:
                anatomy = _visit(session, "/anatomy")
                page_hashes = {
                    element.page_link.label: element.page_link.page_script_hash
                    for element in anatomy if element.HasField("page_link")
                }
                picker = next(element.button_group for element in anatomy if element.HasField("button_group"))
                # Include the bound parameter that the browser sends on a pill click and a sidebar link.
                rep_key = picker.id.split("-", 2)[-1]
                query = urlencode({rep_key: "2"})
                anatomy = _visit(session, "/anatomy?" + query, page_hash=page_hashes["Anatomy"],
                                 selection=(picker.id, ["2"]))
                self.assertTrue(any("Repetition 2 ·" in element.markdown.body for element in anatomy))

                read = _visit(session, "/?" + query, page_hash=page_hashes["Read"])
                self.assertIn("First repetition answer.", [element.markdown.body for element in read])
                read_picker = next(element.button_group for element in read
                                   if element.HasField("button_group") and element.button_group.label == "Repetitions")
                read_query = "rep=1&rep=2"
                read = _visit(session, "/?" + read_query, page_hash=page_hashes["Read"],
                              selection=(read_picker.id, ["1", "2"]))
                answers = [element.markdown.body for element in read]
                self.assertIn("First repetition answer.", answers)
                self.assertIn("Second repetition answer.", answers)

                anatomy = _visit(session, "/anatomy?" + read_query, page_hash=page_hashes["Anatomy"])
                self.assertTrue(any("Repetition 2 ·" in element.markdown.body for element in anatomy))

    def test_old_and_current_anatomy_links_select_the_repetition(self):
        with sitecustomize.loopback_tcp(), _serve_reader(ROOT / "src", self.study) as (_, _, port):
            for query in ("rep=2", "anatomy-rep=2", "rep=1&anatomy-rep=2"):
                with self.subTest(query=query), _reader_session(port) as session:
                    anatomy = _visit(session, "/anatomy?" + query)
                    self.assertTrue(any("Repetition 2 ·" in element.markdown.body for element in anatomy))

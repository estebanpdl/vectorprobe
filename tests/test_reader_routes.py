from contextlib import contextmanager
from importlib.util import find_spec
import os
from pathlib import Path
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
from tests.test_packaging import build_wheel
from tests.test_reader import cell, write_pair


# Apply the same loopback guard to Streamlit's server process.
SERVER = """
import runpy
import sys
from sitecustomize import loopback_tcp

with loopback_tcp():
    sys.argv = ["streamlit", "run", *sys.argv[1:]]
    runpy.run_module("streamlit", run_name="__main__", alter_sys=True)
"""


@contextmanager
def _serve_reader(package: Path, study: Path):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    app = package / "vectorprobe" / "app"
    env = dict(os.environ,
               PYTHONPATH=os.pathsep.join((str(package), str(Path(sitecustomize.__file__).parent))),
               STREAMLIT_SERVER_PORT=str(port), STREAMLIT_SERVER_HEADLESS="true",
               STREAMLIT_SERVER_FILE_WATCHER_TYPE="none", STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
               STREAMLIT_BROWSER_SERVER_ADDRESS="127.0.0.1")
    command = [sys.executable, "-c", SERVER, str(app / "reader.py"), "--server.address=127.0.0.1",
               "--", str(study)]
    local = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{port}"
    with TemporaryFile() as log, subprocess.Popen(command, cwd=app, env=env, stdout=log,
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


def _first_visit(package: Path, study: Path, link: str):
    from streamlit.proto.BackMsg_pb2 import BackMsg
    from streamlit.proto.ForwardMsg_pb2 import ForwardMsg
    from websockets.sync.client import connect

    target = urlsplit(link)
    request = BackMsg()
    request.rerun_script.page_name = target.path.lstrip("/")
    request.rerun_script.query_string = target.query
    with sitecustomize.loopback_tcp(), _serve_reader(package, study) as (url, local, port):
        with local.open(url + link, timeout=3) as response:
            if response.status != 200:
                raise AssertionError(f"The reader returned HTTP {response.status} for {target.path}.")
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client, connect(
            f"ws://127.0.0.1:{port}/_stcore/stream", sock=client, subprotocols=["streamlit"], close_timeout=2,
        ) as session:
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
                    if reply.script_finished == ForwardMsg.FINISHED_EARLY_FOR_RERUN:
                        elements.clear()
                    elif reply.script_finished == ForwardMsg.FINISHED_SUCCESSFULLY:
                        return elements
                    else:
                        raise AssertionError(f"The reader finished with status {reply.script_finished}.")
            raise TimeoutError("The packaged reader did not finish the first visit.")


@skipUnless(find_spec("streamlit"), "requires the reader extra")
class ReaderRouteTests(TestCase):
    def test_packaged_reader_opens_deep_links_as_the_first_session(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        package = root / "package"
        study = root / "study"
        with ZipFile(build_wheel(root)) as archive:
            archive.extractall(package)

        spanish = dict(narrative="Target question", query_id="question-es", language="es")
        write_pair(study, "sample-main", [
            cell(job="first-question", narrative="First question", planned_order=1),
            cell(job="first-repetition", planned_order=2, **spanish),
            cell(job="linked-es", planned_order=3, repetition_index=2, answer="The linked Spanish answer.", **spanish),
            cell(job="linked-en", narrative="Target question", query_id="question-en", planned_order=4,
                 repetition_index=2, answer="The linked English answer."),
        ])

        for route, title in (("/coverage", "Coverage"), ("/sources", "Sources")):
            with self.subTest(route=route):
                elements = _first_visit(package, study, route)
                self.assertIn(title, [item.heading.body for item in elements if item.HasField("heading")])

        for question in ("Target question · EN question-en / ES question-es",
                         "Target question · ES question-es / EN question-en"):
            with self.subTest(question=question):
                params = dict(question=question, axis="language", model="openrouter:sample/model@sample/fp8",
                              lang="es", search="on", reasoning="on", rep="2")
                elements = _first_visit(package, study, "/?" + urlencode(params))
                self.assertIn("Read", [item.heading.body for item in elements if item.HasField("heading")])
                answers = [item.markdown.body for item in elements if item.HasField("markdown")]
                self.assertIn("The linked Spanish answer.", answers)
                self.assertIn("The linked English answer.", answers)

"""Render one pinned document. All permitted browser resources use the same GET transport."""

from dataclasses import dataclass, field
import re

from .content import page_outcome
from .recipe import USER_AGENT, web_url
from .transport import FetchError, Response


@dataclass
class Visit:
    main: Response
    rendered: bytes | None = None
    resources: list[dict] = field(default_factory=list)


class ResourceRoutes:
    def __init__(self, visit, client, scope, budget, page):
        self.visit = visit
        self.client = client
        self.scope = scope
        self.budget = budget
        self.page = page
        self.main_sent = False
        self.count = 0

    def __call__(self, route):
        request = route.request
        try:
            url = web_url(request.url)
        except ValueError:
            route.abort()
            return
        if (not self.main_sent and request.is_navigation_request() and request.frame == self.page.main_frame
                and url == self.visit.main.url):
            self.main_sent = True
            response = self.visit.main
        elif (request.method == "GET" and not request.is_navigation_request() and
              request.resource_type in {"script", "stylesheet", "xhr", "fetch", "image", "font"} and
              self.count < self.client.limits.max_subresources):
            self.count += 1
            row = dict(url=url, resource_type=request.resource_type)
            self.visit.resources.append(row)
            try:
                response = self.client.get(url, self.scope, self.budget)
                row.update(outcome="received", history=response.history)
            except FetchError as exc:
                row.update(outcome=exc.outcome, history=exc.history)
                route.abort()
                return
        else:
            route.abort()
            return
        # The browser receives entity bytes, never upstream cookies, redirects or authentication.
        headers = {k: v for k, v in response.headers.items() if k not in {"location", "retry-after"}}
        route.fulfill(status=response.status, headers=headers, body=response.body)


def _render(context, visit, client, scope, budget):
    from playwright.sync_api import TimeoutError as BrowserTimeout
    page = context.new_page()
    routes = ResourceRoutes(visit, client, scope, budget, page)
    context.route("**/*", routes)
    context.route_web_socket("**/*", lambda websocket: websocket.close())
    page.goto(visit.main.url, wait_until="domcontentloaded", timeout=client.remaining(budget) * 1000)
    if not routes.main_sent:
        raise FetchError("browser_error", "browser did not receive the pinned main response")
    consent = page.get_by_role("button", name=re.compile(
        r"^(?:reject all(?: cookies)?|continue without accepting|accept all(?: cookies)?|"
        r"accept cookies|agree and continue|aceptar(?: todas)?(?: las cookies)?|rechazar todas)$", re.I))
    for button in consent.all()[:4]:
        if button.is_visible():
            try:
                button.click(timeout=min(5000, client.remaining(budget) * 1000))
            except BrowserTimeout:
                client.remaining(budget)
            break
    # Scrolling fires visibility observers on pages that defer their main article.
    page.mouse.wheel(0, 1400)
    try:
        page.wait_for_function("""() => {
            const article = document.querySelector('article,main,[role=main]') || document.body;
            return article && article.innerText.trim().length >= 80;
        }""", timeout=min(5000, client.remaining(budget) * 1000))
    except BrowserTimeout:
        # Short documents can still provide usable text to the extractor.
        client.remaining(budget)
    # Bound the serialized DOM before transferring it out of Chromium.
    markup = page.locator("html").evaluate("""(el, limit) => {
        const dt = document.doctype;
        const prefix = dt ? new XMLSerializer().serializeToString(dt) + '\\n' : '';
        const html = prefix + el.outerHTML;
        return html.length <= limit && new TextEncoder().encode(html).length <= limit ? html : null;
    }""", client.limits.max_bytes, timeout=client.remaining(budget) * 1000)
    if markup is None:
        raise FetchError("size_limit", "rendered document exceeds the byte limit")
    client.remaining(budget)
    return markup.encode("utf-8")


def render_document(client, main, scope, budget):
    from playwright.sync_api import Error, TimeoutError as BrowserTimeout, sync_playwright
    visit = Visit(main)
    try:
        with sync_playwright() as playwright:
            # Interception serves bytes from the pinned transport. Also disable native
            # egress for channels outside request routing, including workers and WebRTC.
            browser = playwright.chromium.launch(headless=True, chromium_sandbox=True,
                timeout=client.remaining(budget) * 1000,
                args=["--host-resolver-rules=MAP * ~NOTFOUND", "--disable-quic",
                      "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                      "--proxy-server=http://capture.invalid:9", "--proxy-bypass-list=<-loopback>"])
            try:
                context = browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                              user_agent=USER_AGENT)
                return _render(context, visit, client, scope, budget)
            finally:
                browser.close()
    except BrowserTimeout as exc:
        raise FetchError("timeout", str(exc).splitlines()[0]) from exc
    except Error as exc:
        code = "browser_unavailable" if "Executable doesn't exist" in str(exc) else "browser_error"
        raise FetchError(code, "Chromium could not complete the bounded visit") from exc


def visit_page(client, url, scope):
    from .render_process import render
    budget = client.budget()
    main = client.get(url, scope, budget)
    visit = Visit(main)
    if not page_outcome(main):
        visit.rendered = render(client, scope, budget, visit)
    return visit

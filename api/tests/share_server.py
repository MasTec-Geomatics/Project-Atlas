"""A web server that answers like a GoAnywhere share page, such as the RRC's county downloads.

The share tests (tests/test_reference_share.py) run this in a Python container. It serves
the files in each folder of ``SHARE_DIR`` as one share: ``/<folder>/link/share`` lists them
the way GoAnywhere does, every form sent back must carry the session cookie and token, and
a row click answers with the file. Each download is printed as ``download /<folder>/<file>``,
so a test can read from the container's output which files were asked for.

It uses only the Python standard library, because the container has nothing else.
"""

import logging
import os
import re
import sys
from html import escape
from pathlib import Path
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server
from wsgiref.types import StartResponse, WSGIEnvironment

# The folder whose subfolders are the shares.
SHARE_DIR = Path(os.environ.get("SHARE_DIR", "/share"))

# Each download goes to the container's output, for the test to read.
log = logging.getLogger("share_server")

# The port the server listens on.
PORT = int(os.environ.get("PORT", "8000"))

# The session cookie the server hands out and expects back.
SESSION = "JSESSIONID=test-session"

# The form field that carries the page's token, and how many rows the listing must ask for.
VIEW_STATE = "javax.faces.ViewState"
ROWS_PER_PAGE = "1000"

# The page's session token, and the token after every file is listed.
PAGE_VIEW_STATE = "page-view-state"
LIST_VIEW_STATE = "list-view-state"

# The share page, and where its form is sent: /<folder>/link/share and /<folder>/link/godrivesubmit.
SHARE_PAGE = re.compile(r"^/([^/]+)/link/share$")
SUBMIT = re.compile(r"^/([^/]+)/link/godrivesubmit$")

# The click on a file's row, as the form sends it.
ROW_CLICK = re.compile(r"^fileTable:(\d+):j_id_2f$")

# An answer: its HTTP status, body, and content type.
Reply = tuple[str, bytes, str]


def share_files(folder: str) -> list[str]:
    """Return the names of the files in a share, in the order the share lists them."""
    return sorted(path.name for path in (SHARE_DIR / folder).iterdir() if path.is_file())


def file_rows(names: list[str]) -> str:
    """Return the table rows a share page shows for its files."""
    return "".join(
        f'<tr><td><a href="#" onclick="myfaces.oam.submitForm('
        f"'fileList','fileTable:{index}:j_id_2f');return false;\">{escape(name)}</a></td></tr>"
        for index, name in enumerate(names)
    )


def share_page(folder: str) -> str:
    """Return a share page that shows only its first file, like a first page of rows."""
    return (
        "<html><body>"
        f'<form id="fileList" name="fileList" method="post" action="/{folder}/link/godrivesubmit">'
        f"<table>{file_rows(share_files(folder)[:1])}</table>"
        '<input type="hidden" name="javax.faces.ViewState" '
        f'id="j_id__v_0:javax.faces.ViewState:1" value="{PAGE_VIEW_STATE}" />'
        "</form></body></html>"
    )


def every_row_answer(folder: str) -> str:
    """Return the answer to the request for every row: the table, then the new token."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<partial-response id="j_id__v_0"><changes>'
        f'<update id="fileTable"><![CDATA[<table>{file_rows(share_files(folder))}</table>]]>'
        "</update>"
        '<update id="j_id__v_0:javax.faces.ViewState:1">'
        f"<![CDATA[{LIST_VIEW_STATE}]]></update>"
        "</changes></partial-response>"
    )


def form_values(environ: WSGIEnvironment) -> dict[str, str]:
    """Read a request's form fields."""
    length = int(environ.get("CONTENT_LENGTH") or "0")
    body = environ["wsgi.input"].read(length).decode()
    return {key: values[0] for key, values in parse_qs(body, keep_blank_values=True).items()}


def listing_reply(folder: str, form: dict[str, str]) -> Reply:
    """Answer the request for every row, if it sends the page's token and the row count."""
    if form.get(VIEW_STATE) != PAGE_VIEW_STATE or form.get("fileTable_rows") != ROWS_PER_PAGE:
        return "400 Bad Request", b"Bad listing request", "text/plain"
    return "200 OK", every_row_answer(folder).encode(), "text/xml"


def download_reply(folder: str, form: dict[str, str]) -> Reply:
    """Answer a row click with its file, if it sends the listing's token and one row."""
    clicked = [int(found.group(1)) for key in form if (found := ROW_CLICK.match(key))]
    if form.get(VIEW_STATE) != LIST_VIEW_STATE or len(clicked) != 1:
        return "400 Bad Request", b"Bad download request", "text/plain"
    name = share_files(folder)[clicked[0]]
    log.info("download /%s/%s", folder, name)
    return "200 OK", (SHARE_DIR / folder / name).read_bytes(), "application/force-download"


def reply(environ: WSGIEnvironment) -> Reply:
    """Answer one request the way a GoAnywhere share does."""
    path = environ["PATH_INFO"]
    if environ["REQUEST_METHOD"] == "GET":
        page = SHARE_PAGE.match(path)
        if page is None:
            return "200 OK", b"<html><body>Not a share</body></html>", "text/html"
        return "200 OK", share_page(page.group(1)).encode(), "text/html"
    submit = SUBMIT.match(path)
    if submit is None or environ.get("HTTP_COOKIE") != SESSION:
        return "403 Forbidden", b"No session", "text/plain"
    if environ.get("HTTP_FACES_REQUEST") == "partial/ajax":
        return listing_reply(submit.group(1), form_values(environ))
    return download_reply(submit.group(1), form_values(environ))


def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
    """Answer like a GoAnywhere share page; a page request hands out the session cookie."""
    status, body, content_type = reply(environ)
    headers = [("Content-Type", content_type), ("Content-Length", str(len(body)))]
    if environ["REQUEST_METHOD"] == "GET":
        headers.append(("Set-Cookie", f"{SESSION}; Path=/"))
    start_response(status, headers)
    return [body]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    # An empty host listens on every address, so the test can reach the server in its container.
    server = make_server("", PORT, app)
    # Logged once the server is listening; the tests wait for this line before using it.
    log.info("Serving shares from %s on port %s", SHARE_DIR, PORT)
    server.serve_forever()

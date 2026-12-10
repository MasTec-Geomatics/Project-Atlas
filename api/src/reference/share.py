"""Read files from a GoAnywhere share page, such as the RRC's county downloads.

A share page, such as ``https://mft.rrc.texas.gov/link/<id>``, lists its files in a
table, 250 to a page. A file has no link of its own: clicking it sends the page back to
the server with the page's session token and the row clicked, and the server answers
with the file. A share is read the same way:

1. Open the share page, keeping its session cookie and token.
2. Ask for every row on one page, which also lists every file.
3. Ask for a file by its row.
"""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

import httpx

# The token a GoAnywhere page sends back with every request.
VIEW_STATE = "javax.faces.ViewState"

# Rows on one page, more than any share holds, so every file is listed at once.
ROWS_PER_PAGE = "1000"

# The click on a file's row, such as ``fileTable:12:j_id_2f``.
ROW_CLICK = re.compile(r"'(fileTable:\d+:[^']+)'")

# Each GoAnywhere partial-response update has a component ID and a CDATA payload.
UPDATES = re.compile(
    r"""<update\s+id\s*=\s*["']([^"']+)["']\s*>\s*<!\[CDATA\[(.*?)]]>\s*</update\s*>""",
    re.DOTALL,
)


class ShareError(Exception):
    """A share page didn't answer the way GoAnywhere pages do."""


class SharePage(HTMLParser):
    """Read a share page's form, its token, and the click for each file it lists.

    Attributes:
        action: Where the page's form is sent.
        view_state: The page's session token.
        files: Each file name to the click that asks for it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.view_state: str | None = None
        self.files: dict[str, str] = {}
        self.click: str | None = None
        self.text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Note the form, the token, and the start of each file's link."""
        values = dict(attrs)
        if tag == "form" and values.get("id") == "fileList":
            self.action = values.get("action")
        elif tag == "input" and values.get("name") == VIEW_STATE:
            self.view_state = values.get("value")
        elif tag == "a":
            match = ROW_CLICK.search(values.get("onclick") or "")
            self.click = match.group(1) if match else None
            self.text = ""

    def handle_data(self, data: str) -> None:
        """Collect a file link's text, which is the file name."""
        if self.click is not None:
            self.text += data

    def handle_endtag(self, tag: str) -> None:
        """Record a file link's name and click when the link ends."""
        if tag == "a" and self.click is not None:
            self.files[self.text.strip()] = self.click
            self.click = None


@dataclass
class Share:
    """An open share page.

    Attributes:
        client: The HTTP client holding the page's session cookie.
        action: Where the page's form is sent.
        view_state: The page's session token.
        files: Each file name to the click that asks for it.
        trace: The shared connection trace for listing and downloading.
    """

    client: httpx.Client
    action: str
    view_state: str
    files: dict[str, str]
    trace: Callable[[str, dict[str, Any]], None]


@contextmanager
def open_share(
    url: str, timeout: httpx.Timeout, trace: Callable[[str, dict[str, Any]], None]
) -> Iterator[Share]:
    """Open a share page and list every file on it.

    Args:
        url: The share page, such as ``https://mft.rrc.texas.gov/link/<id>``.
        timeout: Connect and read timeouts.
        trace: Receives connection events so a stalled request can be stopped.

    Yields:
        The open share.

    Raises:
        ShareError: The page isn't a GoAnywhere share page.
        httpx.HTTPError: The page couldn't be reached.
    """
    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        response = client.get(url, extensions={"trace": trace})
        response.raise_for_status()
        page = SharePage()
        page.feed(response.text)
        if page.action is None or page.view_state is None:
            raise ShareError("The provider response is not a share page.")
        action = urljoin(str(response.url), page.action)

        every_row = client.post(
            action,
            data={
                "javax.faces.partial.ajax": "true",
                "javax.faces.source": "fileTable",
                "javax.faces.partial.execute": "fileTable",
                "javax.faces.partial.render": "fileTable",
                "fileTable": "fileTable",
                "fileTable_pagination": "true",
                "fileTable_first": "0",
                "fileTable_rows": ROWS_PER_PAGE,
                "fileTable_skipChildren": "true",
                "fileTable_encodeFeature": "true",
                "fileList": "fileList",
                VIEW_STATE: page.view_state,
            },
            headers={"Faces-Request": "partial/ajax", "X-Requested-With": "XMLHttpRequest"},
            extensions={"trace": trace},
        )
        every_row.raise_for_status()
        updates = UPDATES.findall(every_row.text)
        parts = [part for component, part in updates if component.rsplit(":", 1)[-1] == "fileTable"]
        if not parts:
            raise ShareError("The provider did not return a valid share listing.")
        table = SharePage()
        for part in parts:
            table.feed(part)
        view_state = next(
            (part for component, part in updates if VIEW_STATE in component), page.view_state
        )
        yield Share(
            client=client, action=action, view_state=view_state, files=table.files, trace=trace
        )


@contextmanager
def stream_file(
    share: Share,
    name: str,
    timeout: httpx.Timeout,
) -> Iterator[httpx.Response]:
    """Ask a share for one of its files.

    Args:
        share: The open share.
        name: The file name, such as ``pipeline001.zip``.
        timeout: Connect and read timeouts.

    Yields:
        The response, with the file as its body.

    Raises:
        ShareError: The share has no file by that name.
        httpx.HTTPError: The file couldn't be downloaded.
    """
    click = share.files.get(name)
    if click is None:
        raise ShareError(f"The share has no file named {name}")
    data = {
        "fileTable_rppDD": ROWS_PER_PAGE,
        "fileTable_selection": "",
        "fileList_SUBMIT": "1",
        VIEW_STATE: share.view_state,
        click: click,
    }
    with share.client.stream(
        "POST", share.action, data=data, timeout=timeout, extensions={"trace": share.trace}
    ) as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").startswith("text/html"):
            raise ShareError("The provider returned a web page in place of the share file.")
        yield response

"""For pytest (`-p installer.edge_plugin`): every browser the tests open is this computer's Edge, as in
the installed app, and never Playwright's own."""

from playwright.sync_api import BrowserType

_launch = BrowserType.launch


def _edge(self, *args, **kwargs):
    kwargs["channel"] = "msedge"
    return _launch(self, *args, **kwargs)


BrowserType.launch = _edge

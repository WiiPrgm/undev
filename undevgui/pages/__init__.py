from .ndev import NdevPage
from .drive import DrivePage
from .discs import MakePage
from .software import SoftwarePage
from .settings import SettingsPage
from .log import LogPage
from .debug import DebugPage
from .library import LibraryPage
from .mockups import MonitorMock, NetworkMock

PAGES = [  # (sidebar label, class)
    ("NDEV", NdevPage),
    ("Game library", LibraryPage),
    ("Disc drive", DrivePage),
    ("Debug output", DebugPage),
    ("Make DLF / RPF", MakePage),
    ("NDEV software", SoftwarePage),
    ("Settings", SettingsPage),
    ("Log", LogPage),
]
PROPOSED = [  # mockups to approve or reject
    ("Disc access monitor", MonitorMock),
    ("Network hub", NetworkMock),
]

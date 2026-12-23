from .ndev import NdevPage
from .drive import DrivePage
from .discs import MakePage
from .software import SoftwarePage
from .settings import SettingsPage
from .log import LogPage
from .mockups import LibraryMock, MonitorMock, DebugMock, NetworkMock

PAGES = [  # (sidebar label, class)
    ("NDEV", NdevPage),
    ("Disc drive", DrivePage),
    ("Make DLF / RPF", MakePage),
    ("NDEV software", SoftwarePage),
    ("Settings", SettingsPage),
    ("Log", LogPage),
]
PROPOSED = [  # mockups to approve or reject
    ("Game library", LibraryMock),
    ("Disc access monitor", MonitorMock),
    ("Debug output", DebugMock),
    ("Network hub", NetworkMock),
]

from .ndev import NdevPage
from .drive import DrivePage
from .discs import MakePage
from .software import SoftwarePage
from .settings import SettingsPage
from .log import LogPage
from .debug import DebugPage
from .mockups import LibraryMock, MonitorMock, NetworkMock

PAGES = [  # (sidebar label, class)
    ("NDEV", NdevPage),
    ("Disc drive", DrivePage),
    ("Debug output", DebugPage),
    ("Make DLF / RPF", MakePage),
    ("NDEV software", SoftwarePage),
    ("Settings", SettingsPage),
    ("Log", LogPage),
]
PROPOSED = [  # mockups to approve or reject
    ("Game library", LibraryMock),
    ("Disc access monitor", MonitorMock),
    ("Network hub", NetworkMock),
]

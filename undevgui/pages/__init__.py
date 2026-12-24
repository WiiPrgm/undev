from .ndev import NdevPage
from .drive import DrivePage
from .discs import MakePage
from .software import SoftwarePage
from .settings import SettingsPage
from .log import LogPage
from .debug import DebugPage
from .library import LibraryPage
from .monitor import MonitorPage
from .mockups import NetworkMock

PAGES = [  # (sidebar label, class)
    ("NDEV", NdevPage),
    ("Game library", LibraryPage),
    ("Disc drive", DrivePage),
    ("Disc access monitor", MonitorPage),
    ("Debug output", DebugPage),
    ("Make DLF / RPF", MakePage),
    ("NDEV software", SoftwarePage),
    ("Settings", SettingsPage),
    ("Log", LogPage),
]
PROPOSED = [  # mockups to approve or reject
    ("Network hub", NetworkMock),
]

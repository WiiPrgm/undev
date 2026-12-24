from .ndev import NdevPage
from .drive import DrivePage
from .discs import MakePage
from .software import SoftwarePage
from .settings import SettingsPage
from .log import LogPage
from .debug import DebugPage
from .library import LibraryPage
from .monitor import MonitorPage
from .network import NetworkPage

PAGES = [  # (sidebar label, class)
    ("NDEV", NdevPage),
    ("Game library", LibraryPage),
    ("Disc drive", DrivePage),
    ("Disc access monitor", MonitorPage),
    ("Debug output", DebugPage),
    ("Make DLF / RPF / RVM", MakePage),
    ("NDEV software", SoftwarePage),
    ("Settings", SettingsPage),
    ("Network hub", NetworkPage),
    ("Log", LogPage),
]
PROPOSED = [  # mockups to approve or reject
]

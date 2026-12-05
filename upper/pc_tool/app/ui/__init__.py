"""界面页面集合。"""
from .base import Page  # noqa: F401
from .enroll import EnrollPage  # noqa: F401
from .gimbal import GimbalPage  # noqa: F401
from .home import HomePage  # noqa: F401
from .manage import ManagePage  # noqa: F401
from .settings import SettingsPage  # noqa: F401
from .voice import VoicePage  # noqa: F401
from .attendance import AttendancePage

PAGE_CLASSES = [HomePage, EnrollPage, ManagePage, AttendancePage, GimbalPage, VoicePage, SettingsPage]

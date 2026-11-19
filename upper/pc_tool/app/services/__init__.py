"""服务层：摄像头、视觉、云台/语音控制、住户数据。

原则：这里的方法可以被界面线程调用，但**任何阻塞 I/O 与推理都必须落在自己的线程里**。
"""

from .camera import CameraService  # noqa: F401
from .control import ControlService  # noqa: F401
from .data import open_store  # noqa: F401
from .enroll import capture_frames, enroll_owner  # noqa: F401
from .vision import VisionService  # noqa: F401

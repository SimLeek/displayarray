"""
Display any array, webcam, or video file.

display is a function that displays these in their own windows.
"""

__version__ = "2.0.0"

from .window.subscriber_windows import display, breakpoint_display, read_updates, publish_updates
from .window.stream import StreamDisplay
from . import effects
from .window.mglwindow import MglWindow as DirectDisplay
from .window.glfwWindow import GlfwWindow as DirectDisplayGl
#from .window.vkwindow import VulkanWindow as DirectDisplayVk
from .frame.frame_publishing import PubCamCV as DirectRead
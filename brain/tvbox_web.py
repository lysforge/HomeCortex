"""兼容层：保留 start_tvbox_admin_server 符号，底层由 HomeCortex 统一控制台 console_api 承接。"""

from console_api import CONSOLE_PORT as TVBOX_WEB_PORT
from console_api import start_console_server as start_tvbox_admin_server

__all__ = ["TVBOX_WEB_PORT", "start_tvbox_admin_server"]

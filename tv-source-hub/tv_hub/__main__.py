"""tv-source-hub 入口模块。"""

import asyncio

from .server import run_server

if __name__ == "__main__":
    asyncio.run(run_server())

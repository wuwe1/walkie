"""walkie：手机经 tailnet 给电脑打电话。"""

import os
from pathlib import Path

# 声音和 agent 接口的 socket 都放在这里。平时不用设；另起一个服务做测试时指到别处，就不会碰到正在用的那份
STATE = Path(os.environ.get("WALKIE_STATE", Path.home() / ".local/state/walkie"))

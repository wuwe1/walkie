"""walkie：手机经 tailnet 给电脑打电话。"""

import os
from pathlib import Path

# 仓库根：walkie 从仓库里跑（uv sync 把 server/ 装成 editable），通话页 web/、入口 bin/walkie 都按它找
ROOT = Path(__file__).resolve().parents[3]
# 声音和 agent 接口的 socket 都放在这里。平时不用设；另起一个服务做测试时指到别处，就不会碰到正在用的那份
STATE = Path(os.environ.get("WALKIE_STATE", Path.home() / ".local/state/walkie"))

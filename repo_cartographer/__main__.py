"""让 `python -m repo_cartographer` 能直接跑，等价于 console script。

测试与 MCP 客户端都通过这个入口拉起 CLI，缺了它就是
`No module named repo_cartographer.__main__`。
"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())

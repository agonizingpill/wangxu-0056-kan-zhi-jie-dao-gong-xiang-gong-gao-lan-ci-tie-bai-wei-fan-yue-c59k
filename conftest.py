"""工作区根的 pytest 引导：隐藏测试若放在 /workspace/tests 下，
也能导入 /workspace/backend 里的 ``domain`` 包。"""
import os
import sys

BACKEND_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

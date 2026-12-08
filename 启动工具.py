# -*- coding: utf-8 -*-
"""启动入口：python 启动工具.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gui import main

if __name__ == "__main__":
    main()

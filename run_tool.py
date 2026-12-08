# -*- coding: utf-8 -*-
"""启动入口（ASCII 文件名，供 .bat 调用）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _fail_dialog(msg):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("SRWW BGM Tool", msg)
        r.destroy()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        from gui import main
        main()
    except Exception:
        import traceback
        import tempfile
        log = os.path.join(tempfile.gettempdir(), "srww_bgm_tool_error.log")
        tb = traceback.format_exc()
        try:
            with open(log, "w", encoding="utf-8") as f:
                f.write(tb)
        except Exception:
            pass
        _fail_dialog("启动失败，错误详情已写入:\n%s\n\n%s" % (log, tb[-600:]))
        raise

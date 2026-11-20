"""A user-triggered native directory dialog; no browser/window inventory."""
import json
import tkinter as tk
from tkinter import filedialog


def main():
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        value = filedialog.askdirectory(parent=root, title="选择商品图片文件夹", mustexist=True)
        print(json.dumps({"path": value or None}, ensure_ascii=False))
    finally:
        root.destroy()


if __name__ == "__main__":
    main()

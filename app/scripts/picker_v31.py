"""Only opens a user-triggered file/folder dialog; no browser/window inventory."""
import argparse
import json
import tkinter as tk
from tkinter import filedialog


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["images", "output", "report", "liquidation"])
    kind = parser.parse_args().kind
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        if kind == "report":
            value = filedialog.askopenfilename(parent=root, title="选择店铺商品报告", filetypes=[("商品报告", "*.txt *.tsv *.csv *.xlsx"), ("所有文件", "*.*")])
        elif kind == "liquidation":
            value = filedialog.askopenfilename(parent=root, title="选择清算图片",
                                               filetypes=[("图片", "*.jpg *.jpeg *.png *.bmp")])
        else:
            value = filedialog.askdirectory(parent=root, mustexist=True, title="选择图包输出目录" if kind == "output" else "选择原图片目录")
        print(json.dumps({"path": value or None}, ensure_ascii=False))
    finally:
        root.destroy()


if __name__ == "__main__":
    main()

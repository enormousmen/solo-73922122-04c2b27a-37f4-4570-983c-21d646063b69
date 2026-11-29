# 使仓库根目录在 pytest 任意调用方式下都可导入 app 包
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

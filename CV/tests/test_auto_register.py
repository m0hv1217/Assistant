"""已迁移到 CV/tools/register_face_auto.py，旧命令仍可用"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.register_face_auto import main

if __name__ == "__main__":
    print("已迁移到 CV/tools/register_face_auto.py")
    main()

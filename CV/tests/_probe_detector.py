"""探测 py-feat Detector 支持的模型开关"""
import inspect
from feat import Detector

sig = inspect.signature(Detector.__init__)
print("=" * 78)
print(" Detector.__init__ 参数")
print("=" * 78)
for name, param in sig.parameters.items():
    if name == "self":
        continue
    default = param.default
    ann = param.annotation if param.annotation != inspect.Parameter.empty else ""
    print(f"  {name:<25s} default={str(default):<20s} type={ann}")

print()
print("=" * 78)
print(" py-feat 源码位置")
print("=" * 78)
import feat, os
print(f"  {os.path.dirname(feat.__file__)}")

# 尝试从 Detector 的类属性里找默认模型名
print()
print("=" * 78)
print(" Detector 默认模型")
print("=" * 78)
try:
    d = Detector.__dict__
    for k in d:
        if "model" in k.lower():
            print(f"  {k}: {d[k]}")
except Exception as e:
    print(f"  [异常] {e}")
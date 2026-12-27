"""从 config.json 生成示例。先递归脱敏，再独立检查敏感字段和 URL。
校验失败仅报告字段路径且不写文件，输入与输出不得指向同一路径。

用法：
    python scripts/gen_example_config.py
    # 默认读写脚本父目录下的 config.json / config.example.json

    python scripts/gen_example_config.py --src my.json --dst my.example.json
"""


from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from file_lock import atomic_json  # noqa: E402

# 敏感字段名匹配：忽略大小写
SENSITIVE_PATTERN = re.compile(
    r"key|cookie|token|secret|password|webhook|authorization|credential|session|"
    r"signature|fingerprint|verifyfp|bogus|ttwid|s_v_web_id|user_unique_id|(?:^|_)auth(?:$|_)", re.IGNORECASE
)


def _scrub_url(value):
    candidate = value.strip()
    if not candidate.lower().startswith(("https://", "http://", "wss://", "ws://")):
        return value
    try:
        url = urlsplit(candidate)
        host = url.hostname or ""
        if ":" in host:
            host = "[" + host + "]"
        if url.port:
            host += ":" + str(url.port)
        query = [(k, "" if SENSITIVE_PATTERN.search(k) or k.lower() == "auth" else v)
                 for k, v in parse_qsl(url.query, keep_blank_values=True)]
        return urlunsplit((url.scheme, host, url.path, urlencode(query), ""))
    except ValueError:
        return ""


def scrub(obj):
    """递归替换敏感字段值为空字符串。"""
    if isinstance(obj, dict):
        return {
            k: ("" if SENSITIVE_PATTERN.search(k) else scrub(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [scrub(x) for x in obj]
    if isinstance(obj, str):
        return _scrub_url(obj)
    return obj


# 发布校验独立于 SENSITIVE_PATTERN。脱敏漏掉某条规则时仍能拒绝生成。
_EXACT = {"apikey", "accesskey", "webhookurl", "webhook", "authorization",
          "accesstoken", "refreshtoken", "password", "secret", "cookie",
          "sessionid", "signature", "verifyfp", "svwebid", "ttwid", "auth"}
_MARKERS = ("token", "cookie", "password", "secret", "webhook", "credential",
            "signature", "fingerprint", "authorization", "session", "bogus")


def _sensitive(key):
    name = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return name in _EXACT or any(part in name for part in _MARKERS)


def validate_example(obj, path="root"):
    """仅返回字段路径，不包含敏感值。"""
    leaked = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            where = f"{path}.{key}"
            if _sensitive(key) and value not in ("", None, False, [], {}):
                leaked.append(where)
            leaked.extend(validate_example(value, where))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            leaked.extend(validate_example(value, f"{path}[{i}]"))
    elif isinstance(obj, str) and obj.strip().lower().startswith(("http://", "https://", "ws://", "wss://")):
        try:
            url = urlsplit(obj.strip())
            if url.username or url.password or url.fragment:
                leaked.append(path)
            for key, value in parse_qsl(url.query, keep_blank_values=True):
                if value and _sensitive(key):
                    leaked.append(path + ".query." + key)
        except ValueError:
            leaked.append(path)
    return leaked


def retarget_example_paths(config: dict) -> dict:
    """示例配置指向 example 资源目录：clone 后无需真实人设即可直接跑。"""
    anchor = config.get("anchor")
    if isinstance(anchor, dict) and anchor.get("profile_dir") == "anchor_profiles":
        anchor["profile_dir"] = "anchor_profiles.example"
    return config


def main() -> int:
    parser = argparse.ArgumentParser(description="从 config.json 生成脱敏的 config.example.json")
    parser.add_argument("--src", default=str(ROOT / "config.json"),
                        help="输入配置文件路径（默认 项目根/config.json）")
    parser.add_argument("--dst", default=str(ROOT / "config.example.json"),
                        help="输出示例配置路径（默认 项目根/config.example.json）")
    args = parser.parse_args()
    src, dst = Path(args.src), Path(args.dst)

    if src.resolve() == dst.resolve():
        print("[错误] 输入输出不能是同一个文件", file=sys.stderr)
        return 1

    if not src.exists():
        print(f"[错误] 输入文件不存在: {src}", file=sys.stderr)
        return 1

    try:
        with open(src, "r", encoding="utf-8") as f:
            config = json.load(f)
    except Exception as e:
        print(f"[错误] 解析 {src} 失败: {e}", file=sys.stderr)
        return 1

    example = retarget_example_paths(scrub(config))
    leaked = validate_example(example)
    if leaked:
        print(f"[错误] 脱敏校验失败，未写入输出；字段：{leaked}", file=sys.stderr)
        return 1

    try:
        atomic_json(dst, example, indent=2, newline=True)
    except Exception as e:
        print(f"[错误] 写入 {dst} 失败: {e}", file=sys.stderr)
        return 1

    print(f"[OK] 已生成 {dst}（敏感字段已脱敏）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

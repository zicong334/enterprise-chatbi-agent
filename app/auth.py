"""服务端令牌鉴权 —— token → tenant_id 绑定（多租户隔离的服务端信任锚）。

设计动机：修复"调用方自报 tenant_id"的漏洞。此前任何调用方都能在请求体里声称
自己是任意租户，"多租户隔离"建立在调用方诚实之上。本模块把租户身份移到服务端：

  * 配置源优先级：
      1) CHATBI_AUTH_TOKENS 环境变量 —— JSON dict 或 "token:tenant_id,token:tenant_id"
      2) CHATBI_AUTH_CONFIG 环境变量指定的 JSON 文件
      3) config/auth_tokens.json —— 仓库内置的公开演示令牌（生产必须覆盖）
  * 三者皆无 -> 鉴权关闭：保持旧演示行为（信调用方自报 tenant_id），
    并由 /health 如实报告 enabled=false，避免"以为有鉴权其实没有"。
  * 令牌比较用 hmac.compare_digest 防时序侧信道；遍历全部条目保证耗时与命中位置无关。
  * 中间件解析出的租户写入 request.state.tenant_id，各端点以此为准：
    请求体/路径再声明不一致的 tenant_id 直接 403（跨租户越权拒答）。

生产演进路径：上游网关注入 JWT claim（tenant 作为 claim），引擎侧只信服务端会话/网关
鉴权结果；本模块的 token→tenant 映射即可替换为 JWKS 验签，端点侧代码不变。
"""
from __future__ import annotations

import hmac
import json
import os
import threading
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(ROOT, "config", "auth_tokens.json")


@dataclass
class AuthConfig:
    enabled: bool
    tokens: dict[str, int] = field(default_factory=dict)
    source: str = "未配置"

    def authenticate(self, token: str | None) -> int | None:
        """常量时间比较全部令牌; 未命中返回 None。

        不提前 break: 命中与否的比较次数一致, 不给时序探测留通道。
        """
        if not self.enabled or not token:
            return None
        hit: int | None = None
        for tok, tid in self.tokens.items():
            if hmac.compare_digest(token, tok):
                hit = tid
        return hit


def parse_token_pairs(raw: str) -> dict[str, int]:
    """解析 "tok:1,tok2:2" 或 JSON dict 两种写法; "_" 前缀键视为注释跳过。"""
    raw = raw.strip()
    if raw.startswith("{"):
        obj = json.loads(raw)
    else:
        obj = {}
        for pair in raw.split(","):
            pair = pair.strip()
            if not pair:
                continue
            tok, sep, tid = pair.partition(":")
            if not sep:
                raise ValueError(f"缺少 ':' 分隔: {pair!r}")
            obj[tok.strip()] = int(tid.strip())
    out: dict[str, int] = {}
    for k, v in obj.items():
        if str(k).startswith("_"):
            continue
        out[str(k)] = int(v)
    return out


def _label_source(path: str) -> str:
    try:
        rel = os.path.relpath(path, ROOT)
        if not rel.startswith(".."):
            return f"文件 {rel}"
    except ValueError:
        pass
    return "文件(外部路径)"


def load_auth_config() -> AuthConfig:
    env = os.environ.get("CHATBI_AUTH_TOKENS", "").strip()
    if env:
        tokens = parse_token_pairs(env)
        if not tokens:
            raise RuntimeError("CHATBI_AUTH_TOKENS 已设置但未解析出任何 token→tenant 映射")
        return AuthConfig(True, tokens, "环境变量 CHATBI_AUTH_TOKENS")
    path = os.environ.get("CHATBI_AUTH_CONFIG", DEFAULT_CONFIG_PATH)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        tokens = {str(k): int(v) for k, v in obj.items() if not str(k).startswith("_")}
        return AuthConfig(bool(tokens), tokens, _label_source(path))
    return AuthConfig(False, {}, "未配置")


_lock = threading.Lock()
_cached: AuthConfig | None = None


def get_auth() -> AuthConfig:
    global _cached
    with _lock:
        if _cached is None:
            _cached = load_auth_config()
        return _cached


def reset_auth_cache() -> None:
    """重读配置(测试注入 / 配置热轮换用)。"""
    global _cached
    with _lock:
        _cached = None

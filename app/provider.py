"""真实 LLM 提供方适配器 —— 通过 OpenAI 兼容接口调用 DeepSeek, 失败自动降级.

Key 解析顺序(全部只读, 不打印明文):
  1. 进程环境变量 LLM_API_KEY / DEEPSEEK_API_KEY
  2. Windows 用户环境变量(通过 winreg 读取 HKCU Environment 键)
  3. 项目根目录 .env(可选)
  4. 无 Key -> 返回 None, 上层回退到离线 Mock 适配器

设计要点:
  * 后端默认仍可离线启动(无 Key 也能跑), 真实模型是增强项而非硬依赖。
  * Key 永不出现在日志/响应/异常文本中, 只记录是否可用与掩码前缀。
  * 网络调用有超时与重试上限, 失败时抛 LLMError, 由上层降级。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MODEL = "deepseek-flash"


class LLMError(RuntimeError):
    """真实模型调用失败。"""


@dataclass
class ProviderConfig:
    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: int = 60

    @property
    def masked_key(self) -> str:
        k = self.api_key
        return f"{k[:6]}***{k[-3:]}" if len(k) > 10 else "***"


def _read_windows_user_env(name: str) -> str | None:
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
            return str(value)
    except Exception:
        return None


def _read_dotenv(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def resolve_provider_config(project_root: str | None = None) -> ProviderConfig | None:
    """按优先级解析出可用的真实模型配置; 无 Key 返回 None。"""
    root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dotenv = _read_dotenv(os.path.join(root, ".env"))

    def pick(*names: str) -> str | None:
        for n in names:
            v = os.environ.get(n)
            if v:
                return v
            v = _read_windows_user_env(n)
            if v:
                return v
            v = dotenv.get(n)
            if v:
                return v
        return None

    api_key = pick("LLM_API_KEY", "DEEPSEEK_API_KEY")
    if not api_key:
        return None
    base_url = pick("LLM_BASE_URL", "DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL
    model = pick("LLM_MODEL", "DEEPSEEK_MODEL") or DEFAULT_MODEL
    return ProviderConfig(api_key=api_key, base_url=base_url.rstrip("/"), model=model)


def chat_completion(cfg: ProviderConfig, system: str, user: str,
                    max_tokens: int = 1200, temperature: float = 0.0,
                    retries: int = 2) -> dict[str, Any]:
    """调用 OpenAI 兼容的 /chat/completions, 返回 {content, usage, model}。"""
    payload = {
        "model": cfg.model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "max_tokens": max_tokens,
        "temperature": temperature,
        "stream": False,
    }
    data = json.dumps(payload).encode("utf-8")
    url = f"{cfg.base_url}/chat/completions"
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Authorization": f"Bearer {cfg.api_key}",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            usage = body.get("usage", {}) or {}
            return {
                "content": content,
                "usage": {
                    "input_tokens": int(usage.get("prompt_tokens", 0)),
                    "output_tokens": int(usage.get("completion_tokens", 0)),
                },
                "model": body.get("model", cfg.model),
            }
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")[:300]
            last_err = LLMError(f"HTTP {exc.code}: {body}")
            if exc.code in (401, 403, 404):
                break  # 认证/路由错误重试无意义
        except Exception as exc:  # noqa: BLE001
            last_err = LLMError(f"{type(exc).__name__}: {exc}")
        if attempt < retries:
            time.sleep(1.2 * (attempt + 1))
    raise last_err or LLMError("未知错误")

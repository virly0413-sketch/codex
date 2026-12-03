"""Admin-only HTTP client. The remote authorization server never receives an Excel file."""

from urllib.parse import urlparse

import requests

from revenue_core import CHANNEL_ID, CURRENCY, MONTH, YEAR


class RemoteClient:
    def __init__(self, base_url: str, admin_key: str):
        self.base_url = base_url.rstrip("/")
        parsed = urlparse(self.base_url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}):
            raise ValueError("远程授权地址必须使用 HTTPS；本机测试可用 http://localhost。")
        if not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("请输入授权服务的根地址，例如 https://auth.example.com")
        if len(admin_key) < 32:
            raise ValueError("管理员密钥格式不正确。")
        self.headers = {"X-Admin-Key": admin_key}

    def _post(self, route: str, payload: dict, timeout: int = 60) -> dict:
        response = requests.post(self.base_url + route, headers=self.headers, json=payload, timeout=timeout)
        try:
            data = response.json()
        except ValueError:
            raise ValueError(f"授权服务返回 HTTP {response.status_code}，未收到 JSON。")
        if not response.ok:
            if response.status_code == 401:
                raise ValueError("管理员密钥错误。")
            if data.get("status") == "not_authorized":
                raise ValueError("该频道尚未完成远程授权。")
            raise ValueError(str(data.get("error") or f"HTTP {response.status_code}"))
        return data

    def create_invite(self, channels: list, hours: int = 72) -> str:
        entries = []
        for channel in channels:
            cid, name = channel
            if not CHANNEL_ID.fullmatch(cid):
                raise ValueError(f"频道 {name} 缺少 UC... ID，无法生成安全授权链接。")
            entries.append({"id": cid, "name": name})
        return self._post("/admin/invites", {"channels": entries, "expires_hours": hours}, 20)["invite_url"]

    def authorized_ids(self, ids: list[str]) -> set[str]:
        return set(self._post("/admin/status", {"channel_ids": ids}, 20)["authorized_ids"])

    def revenue(self, channel_id: str, year: int = YEAR, month: int = MONTH) -> dict:
        data = self._post("/admin/revenue", {"channel_id": channel_id, "year": year, "month": month}, 90)
        if data.get("channel_id") != channel_id or data.get("currency") != CURRENCY or data.get("status") != "ok":
            raise ValueError("远程收益响应的频道 ID 或币种不符，未写入表格。")
        return data["report"]

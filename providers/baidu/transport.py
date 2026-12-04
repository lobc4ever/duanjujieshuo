from __future__ import annotations

import http.client
import json
import socket
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import ProviderError


def trusted_url(url: str):
    u = urlsplit(url)
    if (u.scheme != "https" or u.username or u.password or u.port not in (None, 443)
            or not u.hostname or not any(u.hostname == d or u.hostname.endswith("." + d)
                                        for d in ("baidu.com", "baidupcs.com", "baidubce.com", "bcebos.com"))):
        raise ProviderError("UNTRUSTED_DOWNLOAD_URL", "下载地址不是受支持的百度 HTTPS 地址。")


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        trusted_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class HttpTransport:
    def __init__(self, timeout=30, attempts=3):
        self.timeout, self.attempts = timeout, attempts
        self.opener = build_opener(SafeRedirect())

    def open(self, url, *, method="GET", headers=None, data=None):
        trusted_url(url)
        request = Request(url, method=method, data=data, headers={"User-Agent": "pan.baidu.com duanju/1", **(headers or {})})
        for attempt in range(self.attempts):
            try:
                return self.opener.open(request, timeout=self.timeout)
            except HTTPError as e:
                status = e.code
                e.close()
                if status in (401, 403):
                    raise ProviderError("AUTH_EXPIRED", "授权或临时下载地址失效，请重新授权后重试。") from None
                if status == 404:
                    raise ProviderError("SHARE_UNAVAILABLE", "分享或文件不可用，请联系提供方。") from None
                if status not in (408, 429, 500, 502, 503, 504):
                    raise ProviderError("HTTP_ERROR", "网盘请求失败。", details={"http_status": status}) from None
            except (URLError, socket.timeout, OSError, http.client.HTTPException):
                pass
            if attempt + 1 < self.attempts:
                time.sleep(min(2 ** attempt, 4))
        raise ProviderError("NETWORK_INTERRUPTED", "网络中断，已保留下载进度，请重试。", retryable=True)

    def json(self, path, query, form=None, *, multipart=False):
        url = "https://pan.baidu.com" + path + "?" + urlencode(query)
        headers, data = {}, None
        if form is not None:
            if multipart:
                boundary = "duanju-" + uuid.uuid4().hex
                data = b"".join((f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
                                for k, v in form.items()) + f"--{boundary}--\r\n".encode()
                headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
            else:
                data = urlencode(form).encode()
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        with self.open(url, method="POST" if form is not None else "GET", headers=headers, data=data) as response:
            try:
                body = response.read(4 * 1024 * 1024 + 1)
                if len(body) > 4 * 1024 * 1024:
                    raise ValueError()
                result = json.loads(body)
                if not isinstance(result, dict) or "errno" not in result and "error_code" not in result:
                    raise ValueError()
                return result
            except (ValueError, OSError, http.client.HTTPException):
                raise ProviderError("INVALID_PROVIDER_RESPONSE", "网盘未返回有效的 JSON 响应。") from None

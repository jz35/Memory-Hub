"""OpenAI-compatible chat self-check. Only local setup supplies endpoint and credential."""
from dataclasses import dataclass, field
import json
import time
from typing import Callable

import httpx

from ..collaboration_policy import require


@dataclass(frozen=True)
class GenericAPI:
    endpoint: str
    model: str
    credential: Callable[[], str] = field(repr=False)
    transport: httpx.BaseTransport | None = field(default=None, repr=False)

    def echo(self, prompt, cancel, timeout):
        url = httpx.URL(self.endpoint)
        require(url.scheme == "https" and url.host and not url.userinfo and not url.query and not url.fragment)
        secret = self.credential()
        if not secret:
            raise PermissionError
        payload = dict(model=self.model, messages=[dict(role="user", content=prompt)])
        headers = {"Authorization": "Bearer " + secret, "Accept-Encoding": "identity"}
        deadline = time.monotonic() + timeout
        body = bytearray()
        try:
            with httpx.Client(transport=self.transport, trust_env=False, timeout=timeout) as client:
                with client.stream("POST", url, headers=headers, json=payload, follow_redirects=False) as response:
                    if response.status_code in (401, 403):
                        raise PermissionError
                    response.raise_for_status()
                    require(response.headers.get("Content-Encoding", "identity") == "identity")
                    for chunk in response.iter_bytes():
                        require(not cancel.is_set() and len(body) + len(chunk) <= 65536)
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                        body.extend(chunk)
        except httpx.TimeoutException as exc:
            raise TimeoutError from exc
        result = json.loads(body)
        return result["choices"][0]["message"]["content"], self.model

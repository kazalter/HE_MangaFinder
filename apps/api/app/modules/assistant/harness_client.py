"""Local ACP bridge. All citation/proposal validation stays in service.py."""

import json
import os
import re

import httpx


async def via_harness(settings, owner_id, messages, question, output_type):
    sock = os.environ.get("MF_HARNESS_SOCKET")
    if (
        not sock
        or os.path.exists(os.path.join(os.path.dirname(sock), "use-legacy"))
        or settings.agent_base_url.rstrip("/")
        not in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
        or not settings.agent_model.startswith("deepseek-")
    ):
        return None
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=sock),
            timeout=httpx.Timeout(72, connect=2),
            trust_env=False,
        ) as client:
            r = await client.post(
                "http://harness/start",
                json={
                    "owner": owner_id,
                    "key": settings.agent_api_key,
                    "model": settings.agent_model,
                    "system": messages[0]["content"]
                    + "\n只返回符合要求的一个 JSON 对象，不添加 Markdown 格式或说明。",
                    "history": messages[1:-1],
                    "prompt": messages[-1]["content"],
                    "question": question,
                },
            )
            r.raise_for_status()
            text = r.json()["answer"].strip()
            text = re.sub(r"^" + chr(96) * 3 + r"(?:json)?\s*|\s*" + chr(96) * 3 + "$", "", text)
            return output_type.model_validate(json.loads(text))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        # Inference only. SQL is evaluated separately on a read-only connection.
        import logging

        logging.getLogger(__name__).warning(
            "Harness unavailable or invalid JSON, using MangaFinder chat fallback"
        )
        return None

from __future__ import annotations

from typing import Any

import httpx


MODE_INSTRUCTIONS = {
    "techniques": "Donne des explications techniques précises et actionnables.",
    "usages": "Propose un mode d'emploi concret et concis.",
    "resultats": "Aide à interpréter les résultats sans inventer de données absentes.",
    "problemes": "Diagnostique méthodiquement et propose des vérifications ordonnées.",
}


class LocalAssistantClient:
    def __init__(self, server_url: str, model: str, timeout_seconds: float) -> None:
        self.server_url = server_url.rstrip("/")
        self.model = model
        self.timeout_seconds = timeout_seconds

    async def ask(
        self,
        message: str,
        *,
        mode: str,
        history: list[dict[str, str]],
    ) -> str:
        system = (
            "Tu es l'assistant local de Multipix, une application de gestion et "
            "recherche de photos. Réponds en français. Respecte la vie privée : "
            "les données restent locales. N'affirme jamais avoir inspecté des photos "
            "ou résultats qui ne figurent pas dans la conversation. "
            + MODE_INSTRUCTIONS[mode]
        )
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages.extend(history[-10:])
        messages.append({"role": "user", "content": message})
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                f"{self.server_url}/v1/chat/completions",
                json={
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0.2,
                    "max_tokens": 256,
                    "repeat_penalty": 1.15,
                    "stream": False,
                },
            )
            response.raise_for_status()
        choices = response.json().get("choices") or []
        if not choices:
            raise ValueError("The local model returned no answer")
        content = choices[0].get("message", {}).get("content", "")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("The local model returned an empty answer")
        return content.strip()

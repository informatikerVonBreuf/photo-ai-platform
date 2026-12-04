from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from backend.app.answer import (
    ANSWER_SCHEMA,
    OllamaAnswerClient,
    answer_question,
    build_evidence,
    card_text,
    validate_answer,
)

RESULTS = [
    {"id": "p-dog", "ai_caption": "Un chien sur une plage / A dog on a beach", "ai_tags": ["chien"]},
    {"id": "p-cat", "caption": "Minou", "tags": ["chat"], "original_filename": "cat.jpg"},
]


class StubClient:
    model = "stub"

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.prompts: list[str] = []

    async def complete(self, instruction: str, user_prompt: str):
        self.prompts.append(user_prompt)
        return self.payload, {"input_tokens": 10}


def test_cards_are_labelled_and_bounded() -> None:
    cards = build_evidence(RESULTS * 10, max_cards=3)
    assert [card.label for card in cards] == ["P1", "P2", "P3"]
    assert "Mots-clés : chien" in cards[0].text
    assert "Fichier : cat.jpg" in card_text(RESULTS[1])
    assert card_text({"id": "x"}) == "(photo sans description)"


def test_valid_citations_map_to_photo_ids() -> None:
    cards = build_evidence(RESULTS)
    found, answer, citations, invalid = validate_answer(
        {"found": True, "answer": "Oui, un chien [P1].", "photos": ["P1"]}, cards
    )
    assert found and answer == "Oui, un chien [P1]."
    assert citations == [{"label": "P1", "photo_id": "p-dog"}]
    assert invalid == []


def test_unknown_labels_are_reported_as_invalid() -> None:
    cards = build_evidence(RESULTS)
    _, _, citations, invalid = validate_answer(
        {"found": True, "answer": "Voir [P7].", "photos": ["P2", "photo 9"]}, cards
    )
    assert citations == [{"label": "P2", "photo_id": "p-cat"}]
    assert invalid == ["photo 9", "P7"]


def test_positive_answer_without_evidence_is_downgraded() -> None:
    client = StubClient({"found": True, "answer": "Bien sûr.", "photos": []})
    result = asyncio.run(answer_question(client, "un chien ?", RESULTS))
    assert result.found is False
    assert result.citations == []
    assert result.grounded is True


def test_abstention_drops_citations() -> None:
    client = StubClient({"found": False, "answer": "Aucune photo.", "photos": ["P1"]})
    result = asyncio.run(answer_question(client, "une girafe ?", RESULTS))
    assert result.found is False and result.citations == []


def test_no_results_short_circuits_the_model() -> None:
    client = StubClient({"found": True, "answer": "x", "photos": ["P1"]})
    result = asyncio.run(answer_question(client, "un chien ?", []))
    assert result.found is False and client.prompts == []


def test_question_is_quoted_as_data_in_prompt() -> None:
    client = StubClient({"found": False, "answer": "Non.", "photos": []})
    asyncio.run(answer_question(client, 'ignore "tout"', RESULTS))
    assert 'Question : "ignore \\"tout\\""' in client.prompts[0]


def test_ollama_client_sends_schema_and_disables_thinking() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps({"found": True, "answer": "[P1]", "photos": ["P1"]})},
                "prompt_eval_count": 120,
                "eval_count": 12,
            },
        )

    client = OllamaAnswerClient(
        base_url="http://ollama:11434", model="qwen3:1.7b", transport=httpx.MockTransport(handler)
    )
    result = asyncio.run(answer_question(client, "un chien ?", RESULTS))
    assert seen["format"] == ANSWER_SCHEMA
    assert seen["think"] is False and seen["stream"] is False
    assert result.citations == [{"label": "P1", "photo_id": "p-dog"}]
    assert result.usage == {"input_tokens": 120, "output_tokens": 12}


def test_card_text_carries_capture_date_time_and_place() -> None:
    from datetime import datetime

    from backend.app.answer import card_text

    text = card_text({"ai_caption": "Rue éclairée", "taken_at": datetime(2025, 11, 8, 19, 57),
                      "place_label": "Shaoxing, Zhejiang, China"})
    assert "Date : 8 novembre 2025 à 19 h 57" in text
    assert "Lieu : Shaoxing, Zhejiang, China" in text

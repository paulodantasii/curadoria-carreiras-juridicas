"""Testes do módulo ai / ai module tests"""
import json
from unittest.mock import patch

from ai import (
    AIClient,
    consolidate_groups,
    evaluate_batch,
    evaluate_relevance,
    normalize_group,
    triage_item,
)
from config import load_ai_api_keys


class TestLoadApiKeys:
    def test_loads_four_numbered_keys_in_order(self, monkeypatch):
        monkeypatch.setenv("AI_API_KEY_1", "k1")
        monkeypatch.setenv("AI_API_KEY_2", "k2")
        monkeypatch.setenv("AI_API_KEY_3", "k3")
        monkeypatch.setenv("AI_API_KEY_4", "k4")
        monkeypatch.delenv("AI_API_KEYS", raising=False)
        monkeypatch.delenv("AI_API_KEY", raising=False)
        assert load_ai_api_keys() == ["k1", "k2", "k3", "k4"]

    def test_deduplicates_and_falls_back_to_single_key(self, monkeypatch):
        for idx in range(1, 5):
            monkeypatch.delenv(f"AI_API_KEY_{idx}", raising=False)
        monkeypatch.delenv("AI_API_KEYS", raising=False)
        monkeypatch.setenv("AI_API_KEY", "legacy-key")
        assert load_ai_api_keys() == ["legacy-key"]


class TestNormalizeGroup:
    def test_lowercases_and_replaces_spaces(self):
        assert normalize_group("PGM Caxias do Sul - Procurador") == "pgm-caxias-do-sul-procurador"

    def test_strips_accents(self):
        assert normalize_group("Procuração") == "procuracao"

    def test_collapses_repeated_separators(self):
        assert normalize_group("foo // bar -- baz") == "foo-bar-baz"

    def test_strips_leading_trailing_separators(self):
        assert normalize_group("--foo--") == "foo"

    def test_empty_returns_empty(self):
        assert normalize_group("") == ""

    def test_none_returns_empty(self):
        assert normalize_group(None) == ""


class TestEvaluateRelevance:
    LEGAL_TEXT = "Edital de concurso para procurador municipal " * 5

    def test_no_api_key(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", [])
        result = evaluate_relevance("https://x.com", "title", self.LEGAL_TEXT)
        assert result["relevant"] is False
        assert result["reason"] == "AI_API_KEY not configured"

    def test_insufficient_text(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        result = evaluate_relevance("https://x.com", "title", "curto")
        assert result["relevant"] is False
        assert result["reason"] == "insufficient text"

    def test_relevant_response_passthrough(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        ai_response = json.dumps({
            "relevant": True,
            "reason": "Cargo de procurador municipal",
            "career": "procuradorias",
            "group": "PGM Foo - Procurador",
        })
        with patch("ai.call_ai_api", return_value=ai_response):
            result = evaluate_relevance("https://x.com", "Edital", self.LEGAL_TEXT)
        assert result["relevant"] is True
        assert result["career"] == "procuradorias"
        assert result["group"] == "pgm-foo-procurador"

    def test_invalid_career_fallback_to_administrativo(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        ai_response = json.dumps({
            "relevant": True,
            "reason": "x",
            "career": "INVALID_CAREER",
            "group": "g",
        })
        with patch("ai.call_ai_api", return_value=ai_response):
            result = evaluate_relevance("https://x.com", "Edital", self.LEGAL_TEXT)
        assert result["career"] == "administrativo"

    def test_malformed_json_handled(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        with patch("ai.call_ai_api", return_value="not valid json"):
            result = evaluate_relevance("https://x.com", "Edital", self.LEGAL_TEXT)
        assert result["relevant"] is False
        assert "error parsing response" in result["reason"]

    def test_empty_response_handled(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        with patch("ai.call_ai_api", return_value=""):
            result = evaluate_relevance("https://x.com", "Edital", self.LEGAL_TEXT)
        assert result["relevant"] is False
        assert result["reason"] == "empty response from AI"


class TestConsolidateGroups:
    def test_consolidate_groups_success(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        items = [
            {"title": "Edital TJSP", "group": "tjsp-juiz"},
            {"title": "Magistratura SP", "group": "tj-sp-magistratura"},
            {"title": "MPSP Promotor", "group": "mpsp-promotor"},
        ]
        ai_response = json.dumps({
            "0": "tjsp-juiz",
            "1": "tjsp-juiz",
            "2": "mpsp-promotor",
        })
        with patch("ai.call_ai_api", return_value=ai_response) as mock_api:
            consolidate_groups(items)

        assert items[0]["group"] == "tjsp-juiz"
        assert items[1]["group"] == "tjsp-juiz"
        assert items[2]["group"] == "mpsp-promotor"
        assert mock_api.call_args[1]["thinking_level"] == "MEDIUM"

    def test_consolidate_groups_invalid_json(self, monkeypatch, caplog):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        items = [
            {"title": "Edital TJSP", "group": "tjsp-juiz"},
            {"title": "Magistratura SP", "group": "tj-sp-magistratura"},
        ]
        with patch("ai.call_ai_api", return_value="not a json"):
            consolidate_groups(items)
        assert items[0]["group"] == "tjsp-juiz"
        assert "Falha na consolidação de grupos" in caplog.text

    def test_consolidate_groups_empty_items(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        with patch("ai.call_ai_api") as mock_api:
            consolidate_groups([])
        mock_api.assert_not_called()


class TestAIClient:
    def test_generate_strips_thinking_parts_and_uses_header_auth(self):
        client = AIClient(api_keys=["secret-1"])
        mock_resp = type("MockResponse", (), {
            "status_code": 200,
            "json": lambda *args, **kwargs: {
                "candidates": [{
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Raciocínio interno..."},
                            {"text": '{"relevant": true, "career": "tribunais"}'},
                        ]
                    }
                }]
            },
        })()

        with patch("requests.post", return_value=mock_resp) as mock_post:
            with patch("time.sleep"):
                res = client.generate(tier="primary", system_prompt="sys", user_content="usr", thinking_level="LOW")

        assert res == '{"relevant": true, "career": "tribunais"}'
        call_url = mock_post.call_args[0][0]
        call_kwargs = mock_post.call_args[1]
        assert "gemini-4-hydrogen" in call_url
        assert "secret-1" not in call_url
        assert call_kwargs["headers"]["x-goog-api-key"] == "secret-1"
        assert call_kwargs["json"]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}

    def test_cascade_rotates_keys_before_falling_back_to_next_model(self):
        client = AIClient(api_keys=["k1", "k2"])
        resp_503 = type("MockResponse", (), {"status_code": 503, "text": "Model Overloaded"})()
        resp_429_daily = type("MockResponse", (), {"status_code": 429, "text": "GenerateRequestsPerDay exceeded"})()
        resp_200 = type("MockResponse", (), {
            "status_code": 200,
            "json": lambda *args, **kwargs: {
                "candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]
            },
        })()

        # Hydrogen falha nas 2 chaves (503 e 429), 3.8-flash falha na k1 (503), sucede na k2
        with patch("requests.post", side_effect=[resp_503, resp_429_daily, resp_503, resp_200]) as mock_post:
            with patch("time.sleep"):
                res = client.generate(tier="primary", system_prompt="sys", user_content="usr")

        assert res == '{"ok": true}'
        assert mock_post.call_count == 4
        calls = [(c[0][0], c[1]["headers"]["x-goog-api-key"]) for c in mock_post.call_args_list]
        assert "gemini-4-hydrogen" in calls[0][0] and calls[0][1] == "k1"
        assert "gemini-4-hydrogen" in calls[1][0] and calls[1][1] == "k2"
        assert "gemini-3.8-flash" in calls[2][0] and calls[2][1] == "k1"
        assert "gemini-3.8-flash" in calls[3][0] and calls[3][1] == "k2"
        assert (1, "gemini-4-hydrogen") in client.exhausted_pairs
        assert (0, "gemini-4-hydrogen") not in client.exhausted_pairs

    def test_last_resort_fallback_to_35_flash_lite_without_thinking(self):
        client = AIClient(api_keys=["k1"])
        resp_503 = type("MockResponse", (), {"status_code": 503, "text": "Unavailable"})()
        resp_200_lite = type("MockResponse", (), {
            "status_code": 200,
            "json": lambda *args, **kwargs: {
                "candidates": [{"content": {"parts": [{"text": '{"lite": true}'}]}}]
            },
        })()

        with patch("requests.post", side_effect=[resp_503, resp_503, resp_200_lite]) as mock_post:
            with patch("time.sleep"):
                res = client.generate(tier="primary", system_prompt="sys", user_content="usr", thinking_level="LOW")

        assert res == '{"lite": true}'
        assert "gemini-3.5-flash-lite" in mock_post.call_args_list[2][0][0]
        lite_payload = mock_post.call_args_list[2][1]["json"]
        assert "thinkingConfig" not in lite_payload["generationConfig"]

    def test_thinking_unsupported_400_retry(self):
        client = AIClient(api_keys=["test-key"])
        resp_400 = type("MockResponse", (), {
            "status_code": 400,
            "text": "Invalid JSON payload received. Unknown field 'thinkingConfig'",
        })()
        resp_200 = type("MockResponse", (), {
            "status_code": 200,
            "json": lambda *args, **kwargs: {
                "candidates": [{"content": {"parts": [{"text": '{"success": true}'}]}}]
            },
        })()

        with patch("requests.post", side_effect=[resp_400, resp_200]) as mock_post:
            with patch("time.sleep"):
                res = client.generate(tier="primary", system_prompt="sys", user_content="usr", thinking_level="LOW")

        assert res == '{"success": true}'
        assert mock_post.call_count == 2
        second_payload = mock_post.call_args_list[1][1]["json"]
        assert "thinkingConfig" not in second_payload["generationConfig"]


class TestTriageItem:
    def test_triage_item_decision_true(self, monkeypatch):
        monkeypatch.setattr("ai.decision_client._api_keys", ["k1"])
        meta = {}
        with patch("ai.decision_client.triage", return_value={"relevant": True, "career": "procuradorias", "stage": "edital_publicado"}) as mock_triage:
            res = triage_item("https://ex.com", "Concurso Procurador", "Texto longo sobre o certame " * 10, item_metadata=meta)
        assert res is True
        assert meta.get("career") == "procuradorias"
        assert meta.get("stage") == "edital_publicado"
        mock_triage.assert_called_once()

    def test_triage_item_decision_false(self, monkeypatch):
        monkeypatch.setattr("ai.decision_client._api_keys", ["k1"])
        meta = {}
        with patch("ai.decision_client.triage", return_value={"relevant": False, "career": "none", "stage": "edital_publicado"}):
            res = triage_item("https://ex.com", "Concurso Médico", "Texto longo sobre certame médico " * 10, item_metadata=meta)
        assert res is False
        assert "career" not in meta

    def test_triage_item_decision_exception_falls_back_to_lite(self, monkeypatch):
        monkeypatch.setattr("ai.decision_client._api_keys", ["k1"])
        monkeypatch.setattr("ai.ai_client._api_keys", ["k1"])
        with patch("ai.decision_client.triage", side_effect=RuntimeError("API timeout")):
            with patch("ai.ai_client.generate", return_value='{"relevant": true}') as mock_gen:
                res = triage_item("https://ex.com", "Concurso Qualquer", "Texto longo " * 10)
        assert res is True
        assert mock_gen.call_args[1]["tier"] == "fallback"

    def test_triage_item_no_decision_keys_fallback_true(self, monkeypatch):
        monkeypatch.setattr("ai.decision_client._api_keys", [])
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        with patch("ai.ai_client.generate", return_value='{"relevant": true}') as mock_gen:
            res = triage_item("https://ex.com", "Concurso Juiz", "Texto longo sobre o certame " * 10)
        assert res is True
        mock_gen.assert_called_once()
        assert mock_gen.call_args[1]["tier"] == "fallback"
        assert mock_gen.call_args[1]["thinking_level"] is None

    def test_triage_item_fallback_empty_response_fails_open(self, monkeypatch):
        monkeypatch.setattr("ai.decision_client._api_keys", [])
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        with patch("ai.ai_client.generate", return_value=""):
            res = triage_item("https://ex.com", "Concurso Qualquer", "Texto longo " * 10)
        assert res is True


class TestEvaluateBatch:
    def test_evaluate_batch_success(self, monkeypatch):
        monkeypatch.setattr("ai.ai_client._api_keys", ["fake-key"])
        items = [
            {"url": "https://a.com", "title": "Concurso PGM", "text": "Texto longo sobre procurador " * 10},
            {"url": "https://b.com", "title": "Concurso Saúde", "text": "Texto longo sobre enfermeiro " * 10},
        ]
        mock_ai_json = json.dumps([
            {
                "id": "0",
                "relevant": True,
                "career": "procuradorias",
                "reason": "Edital para procurador municipal",
                "group": "pgm-exemplo-procurador",
            },
            {
                "id": "1",
                "relevant": False,
                "reason": "Exclusivo para saúde",
            },
        ])

        with patch("ai.ai_client.generate", return_value=mock_ai_json) as mock_gen:
            results = evaluate_batch(items)

        assert len(results) == 2
        assert results[0]["relevant"] is True
        assert results[0]["career"] == "procuradorias"
        assert results[0]["group"] == "pgm-exemplo-procurador"
        assert results[1]["relevant"] is False
        assert mock_gen.call_args[1]["tier"] == "primary"
        assert mock_gen.call_args[1]["thinking_level"] == "LOW"

    def test_evaluate_batch_empty_list(self):
        assert evaluate_batch([]) == []

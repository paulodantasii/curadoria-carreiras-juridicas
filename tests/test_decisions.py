"""Testes do cliente da API de Decisão / Decision API client tests"""
from unittest.mock import MagicMock, patch

import pytest

from decision_client import DecisionClient


class TestDecisionClient:
    def test_missing_api_key_raises_value_error(self, monkeypatch):
        for idx in range(1, 5):
            monkeypatch.delenv(f"AI_API_KEY_{idx}", raising=False)
        monkeypatch.delenv("AI_API_KEYS", raising=False)
        monkeypatch.delenv("AI_API_KEY", raising=False)
        client = DecisionClient(api_keys=[])
        with pytest.raises(ValueError, match="AI_API_KEY_1..4"):
            client.call_decision("texto de teste", {})

    @patch("requests.post")
    def test_call_decision_sends_header_and_model(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "answers": {
                "has_legal_vacancies": {"type": "noul", "probability": 0.95},
            },
        }
        mock_post.return_value = mock_resp

        client = DecisionClient(api_keys=["secret-key-1"])
        res = client.call_decision("texto exemplo", {"has_legal_vacancies": {}})

        assert res["answers"]["has_legal_vacancies"]["probability"] == 0.95
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["headers"]["x-goog-api-key"] == "secret-key-1"
        assert call_kwargs["json"]["model"] == "gemini-decision-1"
        assert "secret-key-1" not in mock_post.call_args[0][0]

    @patch("time.sleep", return_value=None)
    @patch("requests.post")
    def test_call_decision_rotates_keys_on_429_and_503(self, mock_post, mock_sleep):
        resp_429 = MagicMock(status_code=429, headers={})
        resp_503 = MagicMock(status_code=503, headers={})
        resp_200 = MagicMock(status_code=200)
        resp_200.json.return_value = {"answers": {"ok": True}}
        mock_post.side_effect = [resp_429, resp_503, resp_200]

        client = DecisionClient(api_keys=["k1", "k2", "k3"], min_interval=0.0)
        res = client.call_decision("texto", {})

        assert res == {"answers": {"ok": True}}
        assert mock_post.call_count == 3
        used_keys = [c[1]["headers"]["x-goog-api-key"] for c in mock_post.call_args_list]
        assert used_keys == ["k1", "k2", "k3"]

    def test_extract_legal_snippet(self):
        client = DecisionClient(api_keys=["test-key"])
        full_text = (
            "Aviso de licitação para reforma do prédio da prefeitura.\n"
            "Vagas para nível superior: Engenheiro Civil e Arquiteto.\n"
            "Também haverá vaga para Advogado Municipal com exigência de inscrição regular na OAB.\n"
            "Inscrições no site da prefeitura a partir de segunda-feira."
        )
        snippet = client._extract_legal_snippet(full_text)
        assert "Advogado Municipal" in snippet
        assert "OAB" in snippet
        assert "Aviso de licitação" not in snippet

    @patch.object(DecisionClient, "call_decision")
    def test_triage_direct_approval_with_probability_and_top_option(self, mock_call):
        mock_call.return_value = {
            "answers": {
                "has_legal_vacancies": {"type": "noul", "probability": 0.98},
                "is_exclusive_non_legal": {"type": "noul", "probability": 0.02},
                "is_only_legislative_citation": {"type": "noul", "probability": 0.01},
                "career": {"type": "choice", "top_option": "procuradorias", "confidence": 0.99},
                "stage": {"type": "choice", "top_option": "edital_publicado", "confidence": 0.95},
            }
        }
        client = DecisionClient(api_keys=["test-key"])
        result = client.triage("Concurso PGM", "Vaga para Procurador")

        assert result["relevant"] is True
        assert result["career"] == "procuradorias"
        assert result["stage"] == "edital_publicado"
        assert result["deep_probed"] is False
        assert result["score"] > 0.85

    @patch.object(DecisionClient, "call_decision")
    def test_triage_direct_discard(self, mock_call):
        mock_call.return_value = {
            "answers": {
                "has_legal_vacancies": {"type": "noul", "probability": 0.02},
                "is_exclusive_non_legal": {"type": "noul", "probability": 0.95},
                "is_only_legislative_citation": {"type": "noul", "probability": 0.80},
                "career": {"type": "choice", "top_option": "none", "confidence": 1.0},
                "stage": {"type": "choice", "top_option": "edital_publicado", "confidence": 0.90},
            }
        }
        client = DecisionClient(api_keys=["test-key"])
        result = client.triage("Concurso Saúde", "Vagas para Médico e Enfermeiro")

        assert result["relevant"] is False
        assert result["career"] == "none"
        assert result["deep_probed"] is False
        assert result["score"] < 0.15

    @patch.object(DecisionClient, "call_decision")
    def test_triage_uncertainty_triggers_deep_probe_positive(self, mock_call):
        initial_resp = {
            "answers": {
                "has_legal_vacancies": {"type": "noul", "probability": 0.60},
                "is_exclusive_non_legal": {"type": "noul", "probability": 0.30},
                "is_only_legislative_citation": {"type": "noul", "probability": 0.10},
                "career": {"type": "choice", "top_option": "administrativo", "confidence": 0.65},
                "stage": {"type": "choice", "top_option": "edital_publicado", "confidence": 0.70},
            }
        }
        probe_resp = {
            "answers": {
                "requires_law_degree_explicitly": {"type": "noul", "probability": 0.92},
                "is_purely_non_legal": {"type": "noul", "probability": 0.05},
            }
        }
        mock_call.side_effect = [initial_resp, probe_resp]

        client = DecisionClient(api_keys=["test-key"])
        result = client.triage("Concurso Misto", "Vagas gerais e Assessor Jurídico OAB")

        assert result["relevant"] is True
        assert result["career"] == "administrativo"
        assert result["deep_probed"] is True
        assert mock_call.call_count == 2

    @patch.object(DecisionClient, "call_decision")
    def test_triage_uncertainty_triggers_deep_probe_negative(self, mock_call):
        initial_resp = {
            "answers": {
                "has_legal_vacancies": {"type": "noul", "probability": 0.50},
                "is_exclusive_non_legal": {"type": "noul", "probability": 0.20},
                "is_only_legislative_citation": {"type": "noul", "probability": 0.30},
                "career": {"type": "choice", "top_option": "none", "confidence": 0.60},
                "stage": {"type": "choice", "top_option": "edital_publicado", "confidence": 0.70},
            }
        }
        probe_resp = {
            "answers": {
                "requires_law_degree_explicitly": {"type": "noul", "probability": 0.05},
                "is_purely_non_legal": {"type": "noul", "probability": 0.95},
            }
        }
        mock_call.side_effect = [initial_resp, probe_resp]

        client = DecisionClient(api_keys=["test-key"])
        result = client.triage("Concurso Dúvida", "Apenas servidores da saúde citando lei")

        assert result["relevant"] is False
        assert result["career"] == "none"
        assert result["deep_probed"] is True
        assert mock_call.call_count == 2

    def test_primary_noul_questions_use_valid_criteria_keys(self):
        client = DecisionClient(api_keys=["test-key"])
        questions = client._build_primary_questions()
        noul_questions = [q for q in questions.values() if q.get("type") == "noul"]
        assert len(noul_questions) == 3
        for q in noul_questions:
            criteria = q["criteria"]
            assert "true_description" in criteria
            assert "false_description" in criteria
            assert "true" not in criteria
            assert "false" not in criteria

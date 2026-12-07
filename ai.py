"""Módulo de integração com IA / AI Integration Module

Implementa o funil de curadoria em camadas com pool multi-chaves:
- Etapa 1 (Triagem Ampla / Alto Recall): API de Decisão (com fallback para modelo leve)
- Etapa 2 (Refinamento em Lotes): modelos primários com thinking LOW e fallback leve
- Etapa 3 (Consolidação de Grupos): modelos primários com thinking MEDIUM e fallback leve
- Gerenciamento thread-safe de cotas por par (chave, modelo) e cascata de fallback
"""
import json
import logging
import re
import threading
import time
import unicodedata
from typing import Any, Optional

import requests

from config import CAREER_LABELS, load_ai_api_keys
from decision_client import DecisionClient
from prompts import (
    PROMPT_CONSOLIDATION,
    PROMPT_REFINEMENT_BATCH,
    PROMPT_TRIAGE_LITE,
)

logger = logging.getLogger(__name__)

GENERATION_API_BASE: str = "https://generativelanguage.googleapis.com/v1beta/models"

# Cascata de modelos: primários primeiro, modelo leve por último
PRIMARY_MODELS: list[str] = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
]
FALLBACK_MODELS: list[str] = [
    "gemini-3.5-flash-lite",
]

# Intervalo mínimo (segundos) por par (chave, modelo) para respeitar RPM individual
MODEL_RPM_INTERVALS: dict[str, float] = {
    "gemini-4-hydrogen": 12.5,      # 5 RPM
    "gemini-3.8-flash": 12.5,       # 5 RPM
    "gemini-3.5-flash-lite": 4.2,   # 15 RPM
}

MODEL_TIMEOUTS: dict[str, int] = {
    "gemini-4-hydrogen": 90,
    "gemini-3.8-flash": 90,
    "gemini-3.5-flash-lite": 60,
}

THINKING_CAPABLE_MODELS: set[str] = {
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
}

# Alias para compatibilidade legada
PROMPT_RELEVANCE = PROMPT_REFINEMENT_BATCH


class AIClient:
    """Cliente gerenciador de IA com pool multi-chaves, rate limiting por par e fallback em cascata"""

    def __init__(
        self,
        api_keys: Optional[list[str]] = None,
        api_key: Optional[str] = None,
    ) -> None:
        if api_key is not None:
            self._api_keys: Optional[list[str]] = [api_key] if api_key else []
        elif api_keys is not None:
            self._api_keys = [k for k in api_keys if k]
        else:
            self._api_keys = None

        self._lock = threading.Lock()
        self.exhausted_pairs: set[tuple[int, str]] = set()
        self.cooldown_until: dict[tuple[int, str], float] = {}
        self.last_call_times: dict[tuple[int, str], float] = {}
        self.consecutive_429: dict[tuple[int, str], int] = {}
        self._rr_cursor: dict[str, int] = {}

    @property
    def api_keys(self) -> list[str]:
        if self._api_keys is not None:
            return self._api_keys
        return load_ai_api_keys()

    @staticmethod
    def _is_daily_quota_error(err_text: str) -> bool:
        lower = err_text.lower()
        return any(
            token in lower
            for token in (
                "perday",
                "per day",
                "daily",
                "rpd",
                "generaterequestsperday",
                "quota_limit_value",
            )
        )

    def _build_payload(
        self,
        system_prompt: str,
        user_content: str,
        thinking_level: Optional[str],
        model_name: str,
    ) -> dict[str, Any]:
        """Monta o payload JSON para o endpoint de geração"""
        generation_config: dict[str, Any] = {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        }

        if thinking_level and model_name in THINKING_CAPABLE_MODELS:
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level.upper()}

        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_content}],
                }
            ],
            "generationConfig": generation_config,
        }

        if system_prompt:
            payload["system_instruction"] = {
                "parts": [{"text": system_prompt}]
            }

        return payload

    def _extract_content(self, data: dict[str, Any]) -> str:
        """Extrai o texto da resposta filtrando partes internas de raciocínio"""
        candidates = data.get("candidates", [])
        if not candidates:
            return ""

        parts = candidates[0].get("content", {}).get("parts", [])
        text_parts = [
            p.get("text", "")
            for p in parts
            if not p.get("thought", False) and "text" in p
        ]
        return "".join(text_parts).strip()

    def _candidate_keys_for_model(self, model_name: str, total_keys: int) -> list[int]:
        """Retorna índices de chaves elegíveis em ordem round-robin para o modelo"""
        with self._lock:
            now = time.time()
            start = self._rr_cursor.get(model_name, 0) % total_keys
            ordered = [(start + offset) % total_keys for offset in range(total_keys)]
            eligible = [
                idx
                for idx in ordered
                if (idx, model_name) not in self.exhausted_pairs
                and self.cooldown_until.get((idx, model_name), 0.0) <= now
            ]
            if eligible:
                self._rr_cursor[model_name] = (eligible[0] + 1) % total_keys
            return eligible

    def _reserve_rate_limit_slot(self, key_idx: int, model_name: str) -> None:
        """Reserva o próximo slot temporal do par (chave, modelo) e aguarda fora do lock"""
        min_interval = MODEL_RPM_INTERVALS.get(model_name, 12.5)
        pair = (key_idx, model_name)
        sleep_duration = 0.0

        with self._lock:
            now = time.time()
            last_time = self.last_call_times.get(pair, 0.0)
            target_time = max(now, last_time + min_interval)
            self.last_call_times[pair] = target_time
            sleep_duration = target_time - now

        if sleep_duration > 0:
            time.sleep(sleep_duration)

    def _mark_exhausted(self, key_idx: int, model_name: str) -> None:
        with self._lock:
            self.exhausted_pairs.add((key_idx, model_name))

    def _mark_cooldown(self, key_idx: int, model_name: str, seconds: float) -> None:
        with self._lock:
            pair = (key_idx, model_name)
            self.cooldown_until[pair] = max(
                self.cooldown_until.get(pair, 0.0),
                time.time() + seconds,
            )

    def _record_429(self, key_idx: int, model_name: str, err_text: str) -> bool:
        """Registra erro 429; retorna True se o par foi esgotado na sessão"""
        with self._lock:
            pair = (key_idx, model_name)
            count = self.consecutive_429.get(pair, 0) + 1
            self.consecutive_429[pair] = count
            if self._is_daily_quota_error(err_text) or count >= 2:
                self.exhausted_pairs.add(pair)
                return True
            self.cooldown_until[pair] = max(
                self.cooldown_until.get(pair, 0.0),
                time.time() + 60.0,
            )
            return False

    def _record_success(self, key_idx: int, model_name: str) -> None:
        with self._lock:
            self.consecutive_429[(key_idx, model_name)] = 0

    def generate(
        self,
        tier: str = "primary",
        system_prompt: str = "",
        user_content: str = "",
        thinking_level: Optional[str] = "LOW",
    ) -> str:
        """Executa a chamada à API com rotação de chaves e cascata de modelos"""
        keys = self.api_keys
        if not keys:
            logger.error("Nenhuma chave de API configurada (AI_API_KEY_1..4).")
            return ""

        if tier in ("primary", "flash"):
            models_to_try = PRIMARY_MODELS + FALLBACK_MODELS
        else:
            models_to_try = list(FALLBACK_MODELS)

        for model_name in models_to_try:
            candidate_indices = self._candidate_keys_for_model(model_name, len(keys))
            if not candidate_indices:
                continue

            url = f"{GENERATION_API_BASE}/{model_name}:generateContent"
            timeout = MODEL_TIMEOUTS.get(model_name, 60)

            for key_idx in candidate_indices:
                api_key = keys[key_idx]
                headers = {
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                }
                current_thinking = thinking_level if model_name in THINKING_CAPABLE_MODELS else None

                for attempt in range(2):
                    self._reserve_rate_limit_slot(key_idx, model_name)
                    payload = self._build_payload(system_prompt, user_content, current_thinking, model_name)

                    try:
                        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)

                        if resp.status_code == 200:
                            content = self._extract_content(resp.json())
                            if content:
                                self._record_success(key_idx, model_name)
                                return content
                            logger.warning(
                                "[IA] Modelo %s (chave #%d) retornou resposta vazia (%d/2).",
                                model_name,
                                key_idx + 1,
                                attempt + 1,
                            )
                            continue

                        if resp.status_code == 400:
                            err_text = resp.text
                            if any(tok in err_text for tok in ("thinkingConfig", "thinkingLevel", "thinking")):
                                if current_thinking is not None:
                                    logger.warning(
                                        "[IA] Modelo %s não aceitou thinkingLevel=%s. Retentando sem thinking...",
                                        model_name,
                                        current_thinking,
                                    )
                                    current_thinking = None
                                    continue
                            logger.error(
                                "[IA] Requisição inválida (HTTP 400) em %s (chave #%d): %s",
                                model_name,
                                key_idx + 1,
                                err_text[:300],
                            )
                            self._mark_exhausted(key_idx, model_name)
                            break

                        if resp.status_code in (401, 403):
                            logger.error(
                                "[IA] Chave #%d não autorizada (HTTP %d) para %s.",
                                key_idx + 1,
                                resp.status_code,
                                model_name,
                            )
                            self._mark_exhausted(key_idx, model_name)
                            break

                        if resp.status_code == 429:
                            exhausted = self._record_429(key_idx, model_name, resp.text)
                            if exhausted:
                                logger.warning(
                                    "[IA] Cota esgotada em %s (chave #%d - HTTP 429). Alternando.",
                                    model_name,
                                    key_idx + 1,
                                )
                            else:
                                logger.warning(
                                    "[IA] Limite temporário em %s (chave #%d - HTTP 429). Cooldown de 60s e rotacionando.",
                                    model_name,
                                    key_idx + 1,
                                )
                            break

                        if resp.status_code >= 500:
                            logger.warning(
                                "[IA] Indisponibilidade em %s (chave #%d - HTTP %d). Cooldown de 20s e rotacionando...",
                                model_name,
                                key_idx + 1,
                                resp.status_code,
                            )
                            self._mark_cooldown(key_idx, model_name, 20.0)
                            break

                        logger.error(
                            "[IA] Erro inesperado em %s (chave #%d) [HTTP %d]: %s",
                            model_name,
                            key_idx + 1,
                            resp.status_code,
                            resp.text[:300],
                        )
                        break

                    except requests.exceptions.RequestException as e:
                        logger.warning(
                            "[IA] Falha de rede em %s (chave #%d, tentativa %d/2): %s",
                            model_name,
                            key_idx + 1,
                            attempt + 1,
                            e,
                        )
                        if attempt == 0:
                            time.sleep(1.5)

        logger.error("[IA] Todos os modelos e chaves da cascata falharam ou estão em cooldown.")
        return ""


# Instâncias compartilhadas na execução / Shared client instances
ai_client = AIClient()
decision_client = DecisionClient()


def normalize_group(g: str) -> str:
    """Normaliza o nome do grupo gerado por IA (remove acentos e caracteres especiais)"""
    if not g:
        return ""
    g = unicodedata.normalize("NFKD", g).encode("ascii", "ignore").decode("ascii")
    g = g.lower().strip()
    g = re.sub(r"[^a-z0-9-]", "-", g)
    g = re.sub(r"-+", "-", g).strip("-")
    return g


def _clean_json_string(s: str) -> str:
    """Remove marcações de bloco de código markdown (```json ... ```)"""
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    return s.strip()


def _validate_evaluation(data: Any) -> dict[str, Any]:
    """Valida e normaliza o dicionário de avaliação da IA"""
    if not isinstance(data, dict):
        return {"relevant": False, "reason": "response not a json object"}

    relevant = data.get("relevant")
    if not isinstance(relevant, bool):
        return {"relevant": False, "reason": "missing or invalid 'relevant' field"}

    reason_raw = data.get("reason", "")
    reason = reason_raw if isinstance(reason_raw, str) else str(reason_raw or "")
    result: dict[str, Any] = {"relevant": relevant, "reason": reason}

    if relevant:
        career_raw = data.get("career", "")
        career = career_raw.strip().lower() if isinstance(career_raw, str) else ""
        result["career"] = career if career in CAREER_LABELS else "administrativo"

        group_raw = data.get("group", "")
        result["group"] = normalize_group(group_raw if isinstance(group_raw, str) else "")

    return result


def call_ai_api(
    system_prompt: str,
    user_content: str,
    tier: str = "primary",
    thinking_level: Optional[str] = "LOW",
) -> str:
    """Função central de chamada à IA com rotação de chaves e fallback de modelos"""
    return ai_client.generate(
        tier=tier,
        system_prompt=system_prompt,
        user_content=user_content,
        thinking_level=thinking_level,
    )


def triage_item(url: str, title: str, text: str, item_metadata: Optional[dict[str, Any]] = None) -> bool:
    """Etapa 1: Triagem de alto recall via API de Decisão com fallback defensivo"""
    if not text or len(text) < 50:
        return False

    if decision_client.api_keys:
        try:
            res = decision_client.triage(title, text)
            is_rel = bool(res.get("relevant", False))
            if is_rel and item_metadata is not None:
                item_metadata["career"] = res.get("career")
                item_metadata["stage"] = res.get("stage")
            return is_rel
        except Exception as e:
            logger.warning("[TRIAGEM] Falha na API de Decisão para %s: %s. Tentando fallback leve.", url, e)

    if not ai_client.api_keys:
        return False

    snippet = text[:2000]
    content = f"URL: {url}\nTítulo: {title}\n\nTexto:\n{snippet}"
    response = call_ai_api(
        system_prompt=PROMPT_TRIAGE_LITE,
        user_content=content,
        tier="fallback",
        thinking_level=None,
    )

    if not response:
        logger.warning("[TRIAGEM] Sem resposta da IA para %s. Mantendo como potencialmente relevante por segurança.", url)
        return True

    cleaned = _clean_json_string(response)
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return bool(data.get("relevant", False))
    except Exception:
        logger.warning("[TRIAGEM] Resposta inválida para %s: %s. Mantendo no funil.", url, cleaned[:100])
        return True

    return False


def _evaluate_single_fallback(item: dict[str, Any]) -> dict[str, Any]:
    """Fallback individual caso uma chamada em lote falhe completamente"""
    url = item.get("url", "")
    title = item.get("title") or item.get("real_title") or ""
    text = item.get("text", "")[:4000]
    content = f"URL: {url}\nTítulo: {title}\n\nTexto:\n{text}"

    prompt_single = PROMPT_REFINEMENT_BATCH + "\nAvalie este item único e responda com array contendo apenas 1 objeto JSON [ { ... } ]."
    response = call_ai_api(prompt_single, content, tier="primary", thinking_level="LOW")
    if not response:
        return {"relevant": False, "reason": "empty response from AI in single fallback"}

    cleaned = _clean_json_string(response)
    try:
        data = json.loads(cleaned)
        if isinstance(data, list) and data:
            return _validate_evaluation(data[0])
        if isinstance(data, dict):
            return _validate_evaluation(data)
    except Exception as e:
        logger.warning("[REFINAMENTO] Falha no fallback individual para %s: %s", url, e)

    return {"relevant": False, "reason": "error parsing single fallback"}


def evaluate_batch(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Etapa 2: Validação analítica e geração de resumo/grupo em lote"""
    if not items:
        return []
    if not ai_client.api_keys:
        return [{"relevant": False, "reason": "AI_API_KEY not configured"} for _ in items]

    batch_payload = []
    valid_indices = []
    results: list[Optional[dict[str, Any]]] = [None] * len(items)

    for idx, item in enumerate(items):
        text = item.get("text", "")
        if not text or len(text) < 50:
            results[idx] = {"relevant": False, "reason": "insufficient text"}
            continue

        valid_indices.append(idx)
        url = item.get("url", "")
        title = item.get("title") or item.get("real_title") or ""
        batch_payload.append({
            "id": str(idx),
            "url": url,
            "title": title,
            "text": text[:4000],
        })

    if not valid_indices:
        return [r for r in results if r is not None]

    user_content = json.dumps(batch_payload, ensure_ascii=False, indent=2)
    response = call_ai_api(
        system_prompt=PROMPT_REFINEMENT_BATCH,
        user_content=user_content,
        tier="primary",
        thinking_level="LOW",
    )

    if not response:
        logger.warning("[REFINAMENTO] Lote de %d itens sem resposta da IA. Acionando fallback individual.", len(valid_indices))
        for idx in valid_indices:
            results[idx] = _evaluate_single_fallback(items[idx])
        return [r for r in results if r is not None]

    cleaned = _clean_json_string(response)
    try:
        raw_list = json.loads(cleaned)
        if isinstance(raw_list, list):
            results_by_id: dict[str, dict[str, Any]] = {}
            for obj in raw_list:
                if isinstance(obj, dict) and "id" in obj:
                    results_by_id[str(obj["id"])] = _validate_evaluation(obj)

            for idx in valid_indices:
                str_idx = str(idx)
                if str_idx in results_by_id:
                    results[idx] = results_by_id[str_idx]
                elif idx < len(raw_list) and isinstance(raw_list[idx], dict):
                    results[idx] = _validate_evaluation(raw_list[idx])
                else:
                    results[idx] = {"relevant": False, "reason": "missing from batch response"}
            return [r for r in results if r is not None]
    except Exception as e:
        logger.warning("[REFINAMENTO] Erro ao parsear resposta em lote: %s. Acionando fallback individual.", e)

    for idx in valid_indices:
        results[idx] = _evaluate_single_fallback(items[idx])
    return [r for r in results if r is not None]


def evaluate_relevance(url: str, title: str, text: str) -> dict[str, Any]:
    """Avaliação de relevância de um único item (compatibilidade com chamadas individuais e testes)"""
    if not ai_client.api_keys:
        return {"relevant": False, "reason": "AI_API_KEY not configured"}
    if not text or len(text) < 50:
        return {"relevant": False, "reason": "insufficient text"}

    content = f"URL: {url}\nTítulo: {title}\n\nTexto:\n{text}"
    response = call_ai_api(PROMPT_REFINEMENT_BATCH, content, tier="primary", thinking_level="LOW")
    if not response:
        return {"relevant": False, "reason": "empty response from AI"}

    cleaned = _clean_json_string(response)
    try:
        raw = json.loads(cleaned)
        if isinstance(raw, list) and raw:
            raw = raw[0]
    except json.JSONDecodeError:
        return {"relevant": False, "reason": f"error parsing response: {cleaned}", "raw_response": response}

    result = _validate_evaluation(raw)
    result["raw_response"] = response
    return result


def consolidate_groups(relevant_items: list[dict[str, Any]]) -> None:
    """Etapa 3: Consolida e unifica identificadores de grupo de itens do mesmo certame"""
    if not ai_client.api_keys or len(relevant_items) <= 1:
        return

    items_to_send = [
        {
            "id": str(i),
            "title": item.get("real_title") or item.get("title") or "",
            "reason": item.get("reason", ""),
            "group": item.get("group", ""),
        }
        for i, item in enumerate(relevant_items)
    ]

    content = json.dumps(items_to_send, ensure_ascii=False, indent=2)
    response = call_ai_api(
        system_prompt=PROMPT_CONSOLIDATION,
        user_content=content,
        tier="primary",
        thinking_level="MEDIUM",
    )

    if not response:
        logger.warning("[CONSOLIDAÇÃO] Falha na consolidação de grupos: sem resposta da IA.")
        return

    cleaned = _clean_json_string(response)
    try:
        mapping = json.loads(cleaned)
        if isinstance(mapping, dict):
            for i, item in enumerate(relevant_items):
                str_i = str(i)
                if str_i in mapping:
                    item["group"] = normalize_group(mapping[str_i])
    except json.JSONDecodeError:
        logger.warning("Falha na consolidação de grupos: resposta não é JSON. Limpo: %s", cleaned)
    except Exception as e:
        logger.warning("Falha na consolidação de grupos: %s", e)

"""Cliente da API de Decisão para triagem jurídica / Decision API Client for legal triage

Fornece interface para triagem de alto recall com perguntas paralelas:
- Classificação simultânea (noul + choice) em uma única passagem
- Cálculo determinístico de Composite Score em código
- Deep Probe cirúrgico para desempate autônomo na zona de incerteza (< 90% de certeza)
- Rotação round-robin entre múltiplas chaves de API e resiliência a rate limits (429/503/529)
"""
import logging
import re
import threading
import time
from typing import Any, Optional

import requests

from config import (
    DECISION_API_URL,
    DECISION_CERTAINTY_THRESHOLD,
    DECISION_DEEP_PROBE_CHARS,
    DECISION_DISCARD_THRESHOLD,
    DECISION_MAX_CHARS,
    DECISION_MODEL,
    DECISION_TIMEOUT,
    load_ai_api_keys,
)

logger = logging.getLogger(__name__)

# Palavras-chave para isolamento cirúrgico de trechos em caso de incerteza
_LEGAL_KEYWORDS_RE = re.compile(
    r"\b(direito|oab|advogad\w*|procurad\w*|juiz\w*|magistrad\w*|promotor\w*|defensor\w*|"
    r"judici[aá]ri\w*|jur[ií]dic\w*|cart[oó]ri\w*|tabeli\w*|not[aá]ri\w*|resid[eê]ncia juridica|"
    r"delegad\w*|analista judici[aá]rio|oficial de justi[çc]a|assessor jur[ií]dico|consultor jur[ií]dico)\b",
    re.IGNORECASE,
)


class DecisionClient:
    """Cliente HTTP thread-safe para a API de Decisão com rotação de chaves"""

    def __init__(
        self,
        api_keys: Optional[list[str]] = None,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: float = DECISION_TIMEOUT,
        min_interval: float = 0.4,
    ) -> None:
        if api_key is not None:
            self._api_keys: Optional[list[str]] = [api_key] if api_key else []
        elif api_keys is not None:
            self._api_keys = [k for k in api_keys if k]
        else:
            self._api_keys = None

        self.api_url: str = DECISION_API_URL if api_url is None else api_url
        self.model: str = DECISION_MODEL if model is None else model
        self.timeout: float = timeout
        self.min_interval: float = min_interval

        self._lock = threading.Lock()
        self._rr_cursor: int = 0
        self._last_call_times: dict[int, float] = {}
        self._cooldown_until: dict[int, float] = {}

    @property
    def api_keys(self) -> list[str]:
        if self._api_keys is not None:
            return self._api_keys
        return load_ai_api_keys()

    def _acquire_key(self) -> tuple[int, str]:
        """Seleciona a próxima chave disponível via round-robin respeitando cooldown e pacing"""
        keys = self.api_keys
        if not keys:
            raise ValueError("Nenhuma chave de API configurada (AI_API_KEY_1..4)")

        sleep_for = 0.0
        chosen_idx = 0

        with self._lock:
            now = time.time()
            n = len(keys)
            available = [
                (self._rr_cursor + offset) % n
                for offset in range(n)
                if self._cooldown_until.get((self._rr_cursor + offset) % n, 0.0) <= now
            ]

            if available:
                chosen_idx = available[0]
            else:
                chosen_idx = min(
                    range(n),
                    key=lambda idx: self._cooldown_until.get(idx, 0.0),
                )

            self._rr_cursor = (chosen_idx + 1) % n
            cooldown_end = self._cooldown_until.get(chosen_idx, 0.0)
            last_time = self._last_call_times.get(chosen_idx, 0.0)
            target_time = max(now, cooldown_end, last_time + self.min_interval)
            self._last_call_times[chosen_idx] = target_time
            sleep_for = target_time - now

        if sleep_for > 0:
            time.sleep(min(sleep_for, 30.0))

        return chosen_idx, keys[chosen_idx]

    def _mark_cooldown(self, key_idx: int, seconds: float) -> None:
        with self._lock:
            self._cooldown_until[key_idx] = max(
                self._cooldown_until.get(key_idx, 0.0),
                time.time() + seconds,
            )

    def call_decision(
        self,
        input_text: str,
        questions: dict[str, Any],
        max_retries: int = 4,
    ) -> dict[str, Any]:
        """Executa uma chamada ao endpoint de decisão com rotação de chaves e retentativas"""
        if not self.api_keys:
            raise ValueError("Nenhuma chave de API configurada (AI_API_KEY_1..4)")

        payload = {
            "model": self.model,
            "input": input_text,
            "questions": questions,
        }

        backoff_delay = 1.0
        for attempt in range(max_retries + 1):
            key_idx, api_key = self._acquire_key()
            headers = {
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            }

            try:
                resp = requests.post(
                    self.api_url,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )

                if resp.status_code == 200:
                    return resp.json()

                if resp.status_code in (429, 503, 529):
                    retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                    default_cd = 15.0 if resp.status_code == 429 else 10.0
                    try:
                        cooldown_secs = float(retry_after) if retry_after else default_cd
                    except (TypeError, ValueError):
                        cooldown_secs = default_cd
                    self._mark_cooldown(key_idx, cooldown_secs)
                    logger.warning(
                        "[TRIAGEM] Limite/indisponibilidade na chave #%d (HTTP %d). Rotacionando (tentativa %d/%d).",
                        key_idx + 1,
                        resp.status_code,
                        attempt + 1,
                        max_retries + 1,
                    )
                    if retry_after and len(self.api_keys) == 1:
                        time.sleep(cooldown_secs)
                    continue

                logger.error(
                    "[TRIAGEM] Erro na API de Decisão na chave #%d (HTTP %d): %s",
                    key_idx + 1,
                    resp.status_code,
                    resp.text[:300],
                )
                resp.raise_for_status()

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt >= max_retries:
                    logger.error("[TRIAGEM] Falha de conexão após %d tentativas: %s", max_retries + 1, e)
                    raise
                logger.warning(
                    "[TRIAGEM] Falha temporária de rede na chave #%d (%s). Tentando novamente em %.2fs",
                    key_idx + 1,
                    e,
                    backoff_delay,
                )
                time.sleep(backoff_delay)
                backoff_delay *= 2.0

        raise RuntimeError(f"API de Decisão falhou após {max_retries + 1} tentativas")

    @staticmethod
    def _get_noul_prob(answers: dict[str, Any], key: str) -> float:
        ans = answers.get(key, {})
        if not isinstance(ans, dict):
            return 0.0
        val = ans.get("probability", ans.get("noul", 0.0))
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _get_choice(answers: dict[str, Any], key: str, default: str) -> tuple[str, float]:
        ans = answers.get(key, {})
        if not isinstance(ans, dict):
            return default, 0.0
        opt = ans.get("top_option", ans.get("choice", default))
        conf = ans.get("confidence", 0.0)
        try:
            conf_f = float(conf)
        except (TypeError, ValueError):
            conf_f = 0.0
        return (str(opt) if opt else default), conf_f

    def _extract_legal_snippet(self, text: str, max_chars: int = DECISION_DEEP_PROBE_CHARS) -> str:
        """Extrai seletivamente parágrafos com termos jurídicos para eliminar ruído no desempate"""
        paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
        relevant_parts: list[str] = []
        total_len = 0

        for p in paragraphs:
            if _LEGAL_KEYWORDS_RE.search(p):
                relevant_parts.append(p)
                total_len += len(p)
                if total_len >= max_chars:
                    break

        if relevant_parts:
            return " ".join(relevant_parts)[:max_chars]
        return text[:max_chars]

    def _build_primary_questions(self) -> dict[str, Any]:
        """Monta o lote de 5 perguntas paralelas da triagem primária"""
        return {
            "has_legal_vacancies": {
                "type": "noul",
                "instructions": (
                    "Existe nesta notícia menção a vagas, cargos ou oportunidades específicas "
                    "para a área jurídica ou formação em Direito (ex: Juiz, Promotor, Defensor, "
                    "Procurador, Advogado, Analista/Técnico Judiciário, Cartórios, Residência Jurídica)?"
                ),
                "criteria": {
                    "true_description": "Há cargos ou vagas para a área jurídica ou graduados em Direito (mesmo em concurso misto)",
                    "false_description": "Não há nenhum cargo ou vaga para Direito",
                },
            },
            "is_exclusive_non_legal": {
                "type": "noul",
                "instructions": (
                    "O certame é EXCLUSIVAMENTE para áreas sem relação com Direito "
                    "(ex: apenas saúde, educação/professores, operacionais, limpeza, obras, trânsito)?"
                ),
                "criteria": {
                    "true_description": "Todas as vagas são exclusivamente para áreas não-jurídicas, sem nenhuma vaga jurídica",
                    "false_description": "Há vagas jurídicas ou o certame não é restrito a outras áreas",
                },
            },
            "is_only_legislative_citation": {
                "type": "noul",
                "instructions": (
                    "O texto apenas cita leis, estatutos, decretos ou termos jurídicos genéricos "
                    "sem ofertar vagas para cargos da área de Direito?"
                ),
                "criteria": {
                    "true_description": "Apenas cita legislação como fundamentação legal, sem ofertar cargos para Direito",
                    "false_description": "Oferta vagas ou oportunidades reais para a área jurídica",
                },
            },
            "career": {
                "type": "choice",
                "instructions": "Qual carreira jurídica melhor descreve as vagas ou oportunidade do certame?",
                "criteria": {
                    "tribunais": "Juiz, Analista ou Técnico de Tribunais de Justiça (TJ, TRF, TRT, TRE, STJ, STF)",
                    "mp": "Promotor de Justiça ou servidores do Ministério Público (MPE, MPF, MPT)",
                    "defensoria": "Defensor Público ou servidores da Defensoria Pública (DPE, DPU)",
                    "procuradorias": "Procurador (Bacen, AGU, PGM, PGE, PGFN) ou Advogado Público de estatais",
                    "policiais": "Delegado de Polícia ou carreiras policiais estritamente jurídicas",
                    "cartorios": "Notários e Registradores (Delegações de Notas e Registro)",
                    "administrativo": "Assessor Jurídico, Consultor Jurídico ou Advogado em Prefeituras, Câmaras, Conselhos",
                    "estagio": "Residência Jurídica ou Estágio de Pós-graduação em Direito",
                    "none": "Não há carreira jurídica ou certame irrelevante para Direito",
                },
            },
            "stage": {
                "type": "choice",
                "instructions": "Em qual estágio/fase se encontra o concurso ou processo seletivo?",
                "criteria": {
                    "edital_publicado": "Edital publicado ou inscrições abertas",
                    "banca_definida": "Banca organizadora contratada ou escolhida",
                    "comissao_ou_autorizacao": "Comissão formada, certame autorizado ou estudos iniciados",
                    "retificacao_ou_resultado": "Retificação de edital, homologação de resultados ou convocação",
                    "indeterminado": "Estágio não informado ou notícia geral",
                },
            },
        }

    def _deep_probe_uncertainty(
        self,
        title: str,
        text: str,
        initial_career: str,
    ) -> tuple[bool, str]:
        """Deep Probe de segundo nível para resolver ambiguidades na zona de incerteza"""
        snippet = self._extract_legal_snippet(text)
        input_text = f"Título: {title.strip()}\n\nTrecho focado:\n{snippet}"

        probe_questions = {
            "requires_law_degree_explicitly": {
                "type": "noul",
                "instructions": (
                    "O trecho focado comprova a existência de vagas ou cargos privativos "
                    "para quem tem formação em Direito (exige Bacharelado em Direito, OAB ou Residência Jurídica)?"
                ),
                "criteria": {
                    "true_description": "Sim, há requisito expresso ou cargo privativo da área de Direito",
                    "false_description": "Não há menção a exigência de formação jurídica",
                },
            },
            "is_purely_non_legal": {
                "type": "noul",
                "instructions": (
                    "O trecho focado refere-se exclusivamente a cargos não-jurídicos "
                    "(ex: médicos, enfermagem, professores, engenheiros, técnicos operacionais)?"
                ),
                "criteria": {
                    "true_description": "Refere-se unicamente a cargos sem relação com Direito",
                    "false_description": "Contém cargo ou requisito jurídico",
                },
            },
        }

        try:
            res = self.call_decision(input_text, probe_questions)
            answers = res.get("answers", {})

            law_req = self._get_noul_prob(answers, "requires_law_degree_explicitly")
            non_legal = self._get_noul_prob(answers, "is_purely_non_legal")

            logger.info(
                "[TRIAGEM] Deep Probe -> law_req: %.2f, non_legal: %.2f para '%s'",
                law_req,
                non_legal,
                title[:60],
            )

            if law_req >= 0.50:
                career = initial_career if initial_career != "none" else "administrativo"
                return True, career

            if non_legal >= 0.80 and law_req < 0.20:
                return False, "none"

            # Se ainda houver leve sinal jurídico, fail-open mantendo como relevante
            if law_req >= 0.35 and non_legal < 0.65:
                career = initial_career if initial_career != "none" else "administrativo"
                return True, career

            return False, "none"

        except Exception as e:
            logger.error("[TRIAGEM] Erro no Deep Probe para '%s': %s", title[:60], e)
            return True, initial_career if initial_career != "none" else "administrativo"

    def triage(self, title: str, text: str) -> dict[str, Any]:
        """Executa a triagem completa e autônoma de um item usando a API de Decisão"""
        clean_text = text[:DECISION_MAX_CHARS].strip()
        input_text = f"Título: {title.strip()}\n\nTexto:\n{clean_text}"

        questions = self._build_primary_questions()
        res = self.call_decision(input_text, questions)
        answers = res.get("answers", {})

        p_vacancies = self._get_noul_prob(answers, "has_legal_vacancies")
        p_non_legal = self._get_noul_prob(answers, "is_exclusive_non_legal")
        p_citation = self._get_noul_prob(answers, "is_only_legislative_citation")

        career, career_conf = self._get_choice(answers, "career", "none")
        stage, _ = self._get_choice(answers, "stage", "indeterminado")

        # Composite Decision Score
        composite_score = p_vacancies * (1.0 - p_non_legal) * (1.0 - p_citation)

        logger.debug(
            "[TRIAGEM] '%s': score=%.3f, p_vac=%.2f, p_non=%.2f, p_cit=%.2f, career=%s(%.2f)",
            title[:50],
            composite_score,
            p_vacancies,
            p_non_legal,
            p_citation,
            career,
            career_conf,
        )

        # 1. Aprovação Direta com Alta Certeza (>= 90%)
        if (
            composite_score >= 0.80
            and career != "none"
            and (career_conf >= DECISION_CERTAINTY_THRESHOLD or p_vacancies >= DECISION_CERTAINTY_THRESHOLD)
        ):
            return {
                "relevant": True,
                "career": career,
                "stage": stage,
                "score": composite_score,
                "confidence": career_conf,
                "deep_probed": False,
            }

        # 2. Descarte Direto com Alta Certeza (<= 15%)
        if (
            composite_score <= DECISION_DISCARD_THRESHOLD
            or (career == "none" and career_conf >= DECISION_CERTAINTY_THRESHOLD and p_vacancies <= 0.20)
        ):
            return {
                "relevant": False,
                "career": "none",
                "stage": stage,
                "score": composite_score,
                "confidence": career_conf,
                "deep_probed": False,
            }

        # 3. Zona de Incerteza (Certeza < 90%): Deep Probe Focado
        logger.info(
            "[TRIAGEM] Zona de Incerteza para '%s' (score=%.2f, conf=%.2f). Disparando Deep Probe...",
            title[:60],
            composite_score,
            career_conf,
        )

        is_relevant, final_career = self._deep_probe_uncertainty(title, text, career)

        return {
            "relevant": is_relevant,
            "career": final_career if is_relevant else "none",
            "stage": stage,
            "score": composite_score,
            "confidence": career_conf,
            "deep_probed": True,
        }

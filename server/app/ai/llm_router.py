# ==============================================================================
# ПУТЬ: server/app/ai/llm_router.py
# НАЗНАЧЕНИЕ: Каскадный маршрутизатор вызовов LLM:
#             Primary: Gemini 3.x Flash (Structured Outputs с каскадом моделей)
#             Fallback: DeepSeek-V3 (при сбоях Gemini или confidence < 0.88)
# ==============================================================================
from __future__ import annotations

import asyncio
import json
import logging
from typing import TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types
from openai import AsyncOpenAI
from pydantic import BaseModel

from app.ai.prompts import SYSTEM_INSTRUCTION_PROMPT, TELEGRAM_BATCH_SYSTEM_PROMPT
from app.ai.schemas import ScheduleMutationSchema, TelegramBatchPlanSchema
from app.config import Settings
from app.core.exceptions import UpstreamRateLimitOrTimeoutError

_SchemaT = TypeVar("_SchemaT", bound=BaseModel)

logger = logging.getLogger("chronosentinel.ai.router")


def _format_exc(exc: Exception) -> str:
    detail = str(exc).strip()
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


class CascadingLLMRouter:
    """
    Обеспечивает безотказное извлечение структуры расписания из текста:
    1. Вызывает основную и резервные модели Gemini Flash с нативной валидацией JSON-схемы.
    2. Если все модели Gemini недоступны или вернули confidence_score < 0.88,
       переключает запрос на резервный DeepSeek-V3 API.
    """

    CONFIDENCE_THRESHOLD = 0.88
    DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.1-flash-lite",
    )

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._gemini_client = genai.Client(api_key=settings.gemini_api_key)
        self._deepseek_client: AsyncOpenAI | None = (
            AsyncOpenAI(
                api_key=settings.deepseek_api_key,
                base_url=settings.deepseek_base_url,
                timeout=8.0,
            )
            if settings.deepseek_api_key
            else None
        )

    def _gemini_model_candidates(self) -> list[str]:
        candidates: list[str] = []
        for raw_name in (self._settings.gemini_model, *self.DEFAULT_GEMINI_FALLBACK_MODELS):
            name = raw_name.strip()
            if name and name not in candidates:
                candidates.append(name)
        return candidates

    async def extract_schedule_mutation(
        self, contextual_prompt: str
    ) -> ScheduleMutationSchema:
        """Извлечение одиночной мутации расписания (MS Teams)."""
        return await self._execute_structured_cascade(
            system_prompt=SYSTEM_INSTRUCTION_PROMPT,
            contextual_prompt=contextual_prompt,
            schema_cls=ScheduleMutationSchema,
            max_output_tokens=1024,
        )

    async def extract_telegram_batch(
        self, contextual_prompt: str
    ) -> TelegramBatchPlanSchema:
        """Извлечение 1..N последовательных действий из личной команды в Telegram."""
        return await self._execute_structured_cascade(
            system_prompt=TELEGRAM_BATCH_SYSTEM_PROMPT,
            contextual_prompt=contextual_prompt,
            schema_cls=TelegramBatchPlanSchema,
            max_output_tokens=2048,
        )

    async def _execute_structured_cascade(
        self,
        *,
        system_prompt: str,
        contextual_prompt: str,
        schema_cls: type[_SchemaT],
        max_output_tokens: int,
    ) -> _SchemaT:
        best_gemini_result: _SchemaT | None = None
        gemini_errors: list[str] = []

        # Попытка 1: Primary + резервные модели Gemini Flash (Structured Outputs)
        for model_name in self._gemini_model_candidates():
            try:
                candidate = await asyncio.wait_for(
                    self._call_gemini_structured(
                        model_name=model_name,
                        system_prompt=system_prompt,
                        contextual_prompt=contextual_prompt,
                        schema_cls=schema_cls,
                        max_output_tokens=max_output_tokens,
                    ),
                    timeout=10.0,
                )
                if candidate.confidence_score >= self.CONFIDENCE_THRESHOLD:
                    return candidate
                if (
                    best_gemini_result is None
                    or candidate.confidence_score > best_gemini_result.confidence_score
                ):
                    best_gemini_result = candidate
                logger.info(
                    "Gemini (%s) confidence %.2f < %.2f threshold; cascading to DeepSeek-V3",
                    model_name,
                    candidate.confidence_score,
                    self.CONFIDENCE_THRESHOLD,
                )
                break
            except Exception as exc:  # noqa: BLE001
                err_msg = _format_exc(exc)
                gemini_errors.append(f"{model_name} -> {err_msg}")
                logger.warning("Gemini (%s) failed: %s", model_name, err_msg)

        # Попытка 2: Fallback LLM (DeepSeek-V3)
        if self._deepseek_client is not None:
            try:
                return await asyncio.wait_for(
                    self._call_deepseek_structured(
                        system_prompt=system_prompt,
                        contextual_prompt=contextual_prompt,
                        schema_cls=schema_cls,
                        max_output_tokens=max_output_tokens,
                    ),
                    timeout=9.0,
                )
            except Exception as fallback_exc:
                fallback_err = _format_exc(fallback_exc)
                logger.error("Fallback LLM (DeepSeek-V3) also failed: %s", fallback_err)
                if best_gemini_result is not None:
                    return best_gemini_result
                joined_gemini = "; ".join(gemini_errors) or "no attempts"
                raise UpstreamRateLimitOrTimeoutError(
                    f"Both Gemini ({joined_gemini}) and DeepSeek ({fallback_err}) failed"
                ) from fallback_exc

        if best_gemini_result is not None:
            return best_gemini_result
        joined_gemini = "; ".join(gemini_errors) or "no attempts"
        raise UpstreamRateLimitOrTimeoutError(
            f"Gemini failed ({joined_gemini}) and no DeepSeek fallback configured"
        )

    async def _call_gemini_structured(
        self,
        *,
        model_name: str,
        system_prompt: str,
        contextual_prompt: str,
        schema_cls: type[_SchemaT],
        max_output_tokens: int,
    ) -> _SchemaT:
        # Полноразмерные модели Gemini 3.x тратят max_output_tokens на внутренний reasoning;
        # отключение thinking_budget для non-lite моделей ускоряет ответ до ~1.3с и предотвращает усечение JSON.
        use_thinking_zero = "lite" not in model_name.lower()
        try:
            response = await self._generate_gemini_response(
                model_name=model_name,
                system_prompt=system_prompt,
                contextual_prompt=contextual_prompt,
                schema_cls=schema_cls,
                max_output_tokens=max_output_tokens,
                disable_thinking=use_thinking_zero,
            )
        except genai_errors.ClientError as exc:
            if use_thinking_zero and exc.code == 400:
                logger.debug(
                    "Gemini (%s) rejected thinking_budget=0; retrying without thinking_config",
                    model_name,
                )
                response = await self._generate_gemini_response(
                    model_name=model_name,
                    system_prompt=system_prompt,
                    contextual_prompt=contextual_prompt,
                    schema_cls=schema_cls,
                    max_output_tokens=max_output_tokens,
                    disable_thinking=False,
                )
            else:
                raise

        if not response.text:
            raise ValueError(f"Empty response text from Gemini API ({model_name})")
        return schema_cls.model_validate_json(response.text)

    async def _generate_gemini_response(
        self,
        *,
        model_name: str,
        system_prompt: str,
        contextual_prompt: str,
        schema_cls: type[BaseModel],
        max_output_tokens: int,
        disable_thinking: bool,
    ) -> genai_types.GenerateContentResponse:
        config = genai_types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.0,
            max_output_tokens=max_output_tokens,
            response_mime_type="application/json",
            response_schema=schema_cls,
            thinking_config=(
                genai_types.ThinkingConfig(thinking_budget=0)
                if disable_thinking
                else None
            ),
        )
        return await self._gemini_client.aio.models.generate_content(
            model=model_name,
            contents=contextual_prompt,
            config=config,
        )

    async def _call_deepseek_structured(
        self,
        *,
        system_prompt: str,
        contextual_prompt: str,
        schema_cls: type[_SchemaT],
        max_output_tokens: int,
    ) -> _SchemaT:
        assert self._deepseek_client is not None
        schema_json_str = json.dumps(
            schema_cls.model_json_schema(), ensure_ascii=False
        )
        system_with_schema = (
            f"{system_prompt}\n\n"
            f"You MUST respond with valid JSON strictly conforming to this JSON Schema:\n"
            f"{schema_json_str}"
        )
        completion = await self._deepseek_client.chat.completions.create(
            model=self._settings.deepseek_model,
            messages=[
                {"role": "system", "content": system_with_schema},
                {"role": "user", "content": contextual_prompt},
            ],
            temperature=0.0,
            max_tokens=max_output_tokens,
            response_format={"type": "json_object"},
        )
        raw_json = completion.choices[0].message.content or "{}"
        return schema_cls.model_validate_json(raw_json)
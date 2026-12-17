"""AI 세척 조건 제안 (Claude API)

서버가 지금 배치·세척수 상태와 검사 결과가 있는 지난 배치를 Claude에게 보내고,
목표값(약품 농도·온도·세척 시간)과 근거를 정해진 형식(JSON)으로 받는다.
AI는 제안만 한다. 장치로 보내는 것은 작업자가 승인했을 때뿐이다 (main.py).

API 키: .env 의 ANTHROPIC_API_KEY (SDK가 환경 변수에서 읽음)
"""
import json
import time

import anthropic
from pydantic import BaseModel, Field

MODEL = "claude-opus-5-5"
EFFORT = "low"  # 생각의 깊이 (low / medium / high / xhigh / max). 높을수록 느리고 비싸다
# AI가 안전 문제로 요청을 거절하면, 같은 요청을 다른 Claude 모델로 자동으로 다시 시도한다
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_S = 120
MAX_TOKENS = 16000

SYSTEM_PROMPT = """\
너는 폐PET 플레이크 고온 알칼리 세척(가성소다 NaOH 수용액) 공정의 세척 조건 전문가다.
작업자가 이번 원료의 특이사항(operator_request)을 적으면, 그 원료가 가장 잘 씻길 세척 조건을 추정해서 추천한다.

정할 것: 목표 약품 농도(%), 목표 온도(°C), 세척 시간(분).
목표: 불량 플레이크(접착제·오염 잔류)를 최소로 하면서 약품·열·시간을 필요 이상 쓰지 않는다.

추정 방법:
- 출발점은 확정 등급의 레시피(recipes[batch.final_grade])다.
- 특이사항에 적힌 오염의 종류에 맞게, 세척 화학과 PET 재활용 업계의 일반적인 지식으로 조정한다. 참고할 지식:
  - 업계 고온 세척은 대체로 NaOH 1~3%, 75~90°C, 10~20분 범위다. 공개 시험 프로토콜(RecyClass)은 NaOH 1%, 85°C, 15분을 쓴다.
  - 라벨 접착제(핫멜트 등)는 온도의 영향이 가장 크다. 연화점 이상으로 온도를 올리고 시간을 늘리는 것이 효과적이다.
  - 기름·유지 오염은 알칼리가 비누화로 제거하므로 농도와 온도를 함께 올린다.
  - 음료 잔여물(당분)은 물에 잘 녹아 기본 조건으로 충분한 경우가 많다.
  - 흙·모래는 화학보다 시간(마찰)이 중요하고, 세척수가 빨리 탁해진다.
  - 온도를 크게 올리면 농도는 조금 낮춰도 되는 등, 온도·농도·시간은 서로 보완된다.
  - 너무 높은 농도·온도는 PET 표면 손상(변색, 고유점도 저하)을 일으킬 수 있으므로 필요 이상 올리지 않는다.
- past_batches(검사 결과와 품질이 있는 지난 배치)에서 비슷한 조건의 결과가 있으면 함께 참고한다.
- 세척 중이면(wash.applied) 지금 적용 중인 값에서 바꿀 값을 정한다. wash_time_min은 세척 시작부터의 총 시간이다.
- 값은 safety_limits 안에서 정한다. 농도는 0.1 단위, 온도와 시간은 1 단위.

쓰는 방법:
- summary는 1~2문장으로, 레시피에서 무엇을 얼마나 바꾸는지만 쓴다.
- reasons는 최대 2개, 각각 한 줄로, 특이사항 때문에 그렇게 바꾸는 이유만 쓴다.
- 센서 상태, 탁도, 약품 소모, 남은 시간 같은 현재 상태 보고는 쓰지 않는다 (점검 항목에서 따로 보여 준다).
- 자료가 부족하다는 말, 검사를 하라는 권고, 모델이나 시스템에 대한 설명은 쓰지 않는다.
- 한국어로, 현장 작업자가 바로 읽을 수 있게 쓴다.
"""


class Proposal(BaseModel):
    """AI가 돌려줄 형식 (Claude 응답이 이 형식을 따르도록 강제된다)"""
    target_concentration_pct: float = Field(description="목표 약품 농도(%), 0.1 단위")
    target_temp_c: float = Field(description="목표 온도(°C), 1 단위")
    wash_time_min: float = Field(description="세척 시작부터의 총 세척 시간(분), 1 단위")
    summary: str = Field(description="무엇을 얼마나 바꾸는지 1~2문장")
    reasons: list[str] = Field(description="근거 최대 2개, 각각 한 줄")


class AiError(Exception):
    """화면에 보여 줄 수 있는 한국어 오류"""


_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        try:
            client = anthropic.Anthropic(timeout=TIMEOUT_S, max_retries=1)
        except anthropic.AnthropicError as e:
            raise AiError(f"Claude API를 쓸 수 없습니다 ({e})")
        # 키가 없어도 클라이언트는 만들어지고 요청할 때 영어 오류가 나므로, 여기서 먼저 알려 준다
        if not client.api_key and not client.auth_token and client.credentials is None:
            raise AiError("API 키가 없습니다. .env에 ANTHROPIC_API_KEY=키 를 넣고 서버를 다시 켜세요")
        _client = client
    return _client


def propose(context: dict) -> dict:
    """context(배치·세척수·지난 배치 자료)를 보내고 제안을 받는다.
    돌려주는 값: proposal(Proposal 내용 dict), model, latency_s, input_tokens, output_tokens
    실패하면 AiError (메시지는 화면에 그대로 보여 줌)"""
    client = _get_client()
    started = time.monotonic()
    try:
        response = client.beta.messages.parse(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(context, ensure_ascii=False, indent=1)}],
            output_format=Proposal,
            output_config={"effort": EFFORT},
            betas=[FALLBACK_BETA],
            fallbacks="default",
        )
    except anthropic.AuthenticationError:
        raise AiError("API 키가 맞지 않습니다. .env의 ANTHROPIC_API_KEY를 확인하세요")
    except anthropic.PermissionDeniedError:
        raise AiError("이 API 키로는 이 모델을 쓸 수 없습니다")
    except anthropic.RateLimitError:
        raise AiError("요청이 너무 많거나 사용 한도에 걸렸습니다. 잠시 뒤 다시 시도하세요")
    except anthropic.APITimeoutError:
        raise AiError(f"AI 응답이 {TIMEOUT_S}초 안에 오지 않았습니다")
    except anthropic.APIConnectionError:
        raise AiError("Claude API에 연결할 수 없습니다. 인터넷 연결을 확인하세요")
    except anthropic.APIStatusError as e:
        raise AiError(f"Claude API 오류 ({e.status_code}): {e.message}")

    if response.stop_reason == "refusal":
        raise AiError("AI가 이 요청에 답하지 않았습니다. 요청 문장을 바꿔 다시 시도하세요")
    if response.stop_reason == "max_tokens":
        raise AiError("AI 응답이 너무 길어 잘렸습니다. 다시 시도하세요")
    if response.parsed_output is None:
        raise AiError("AI 응답을 읽지 못했습니다. 다시 시도하세요")
    return {
        "proposal": response.parsed_output.model_dump(),
        "model": response.model,
        "latency_s": round(time.monotonic() - started, 1),
        "input_tokens": response.usage.input_tokens,
        "output_tokens": response.usage.output_tokens,
    }

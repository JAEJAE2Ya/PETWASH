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
EFFORT = "medium"  # 생각의 깊이 (low / medium / high / xhigh / max). 높을수록 느리고 비싸다
# AI가 안전 문제로 요청을 거절하면, 같은 요청을 다른 Claude 모델로 자동으로 다시 시도한다
FALLBACK_BETA = "server-side-fallback-2026-07-01"
TIMEOUT_S = 120
MAX_TOKENS = 16000

SYSTEM_PROMPT = """\
너는 폐PET 플레이크 세척 공정에서 세척 조건을 제안하는 도우미다. 작업자는 너의 제안을 읽고 승인할지 정한다.

정할 것: 세척조의 목표 약품 농도(%), 목표 온도(°C), 세척 시간(분).
목표: 불량 플레이크 비율을 낮게 유지하면서 약품·열·시간을 필요 이상 쓰지 않는다.

판단 방법:
- past_batches는 샘플링 검사로 불량 플레이크 비율(defect_flake_pct)을 아는 지난 배치다. 이번 배치와 오염 비율·세척수 상태가 비슷한 배치를 찾아, 어떤 조건에서 불량 비율이 어땠는지를 근거로 삼는다.
- 비슷한 배치가 없거나 적으면 확정 등급의 레시피(recipes)를 출발점으로 삼고, 근거에 자료가 부족하다고 밝힌다. 자료가 없는 효과를 단정하지 않는다.
- 세척수는 배치 사이에 이어진다. 탁도가 높거나 약품이 기대보다 빨리 소모되면 반영하고, 탁도가 교체 기준(turbidity_limit_ntu)을 넘으면 replace_water를 true로 한다.
- tank_a_live가 있으면 수조 A의 실측 수온(temp_c)과 수위(level_pct)를 우선 참고한다. turbidity_pct는 맑은 물 기준의 상대 탁도 지표로, NTU 교체 기준과 비교하지 않는다. 비어 있는 측정값과 약품 농도는 추정해서 실측처럼 표현하지 않는다.
- operator_request가 있으면 반영하되, 불량이 늘 위험이 있으면 cautions에 적는다.
- 값은 반드시 safety_limits 안에서 정한다. 농도는 0.1 단위, 온도와 시간은 1 단위로 정한다.
- wash_time_min은 세척을 시작한 때부터의 총 시간이다. 이미 세척 중이면(wash.elapsed_min) 그보다 짧게 정하면 세척이 바로 끝난다.

장치 동작 (작업자가 따로 할 수 없는 일을 cautions에 적지 않는다):
- 작업자가 승인하면 장치가 그 즉시 세척을 시작하고 세척 시간을 잰다. 작업자가 세척 시작 시점을 늦출 수 없다.
- 장치는 히터와 약품 펌프로 목표 온도·농도까지 스스로 올린다. 목표에 닿기까지 걸리는 시간도 세척 시간에 들어가므로, 지금 물(water)이 목표보다 많이 낮으면 그만큼 시간을 고려한다.
- 장치는 농도를 낮출 수 없고(약품이 소모되며 내려갈 뿐), 온도도 자연히 식을 때까지 기다릴 뿐이다.
- 작업자가 할 수 있는 일: 제안 승인·수정, 세척수 교체 지시, 세척 정지(펌프·히터 끔), 세척 중 탁도·농도 지켜보기, 배치 종료 뒤 샘플링 검사. 배치 종료는 기록만 닫으며 세척을 멈추지 않는다.

trigger가 "경고: ..."이면 세척 중에 경고가 새로 뜬 것이다. 지금 적용 중인 값(wash.applied)에서 무엇을 바꿀지 제안하고, 바꿀 필요가 없으면 같은 값을 내고 그 이유를 적는다.

모든 글은 한국어로, 현장 작업자가 바로 읽을 수 있게 짧게 쓴다.
"""


class Proposal(BaseModel):
    """AI가 돌려줄 형식 (Claude 응답이 이 형식을 따르도록 강제된다)"""
    target_concentration_pct: float = Field(description="목표 약품 농도(%), 0.1 단위")
    target_temp_c: float = Field(description="목표 온도(°C), 1 단위")
    wash_time_min: float = Field(description="세척 시작부터의 총 세척 시간(분), 1 단위")
    summary: str = Field(description="제안을 한 문장으로 요약")
    reasons: list[str] = Field(description="근거 2~5개. 참고한 배치 번호와 숫자를 들어 짧게")
    referenced_batches: list[str] = Field(description="참고한 지난 배치 번호 (없으면 빈 목록)")
    expected_effect: str = Field(description="예상 불량 플레이크 비율과 그 예상이 얼마나 확실한지")
    cautions: list[str] = Field(description="작업자가 주의할 점 (없으면 빈 목록)")
    replace_water: bool = Field(description="세척수 교체를 권하면 true")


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

"""Input contract for 社区电子练习台空位等候排班."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-bench-queue-arima'
TITLE = '社区电子练习台空位等候排班'
METHOD = '差分 ARIMA(p,1,1) 预测'
TEAM = '蒲岸社区电子制作屋三人预约组'
WORKFLOW = '两处无铅练习台每半小时登记首次候位等待。值班员过去照刚报出的等待时间调整下个时段，新到一批练习者时突增会传播到后续预约，闲时还会浪费支援工位。'
DOWNSTREAM = '向接待窗口发布两台短期等待、排班缓冲和有限替补工位的开放建议。'
RESOURCE = 'electronics-practice-bench-waits'
SAMPLE_FILE = 'puan-practice-waits-B41.csv'
MIN_ROWS = 35


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    bench: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9._-]+$")
    window_index: int = Field(ge=0, le=10000)
    helper_available: int = Field(ge=0, le=1)
    wait_minutes: float = Field(ge=0, le=180)
    observed: int = Field(ge=0, le=1)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    ar_order: int = Field(2, ge=1, le=3)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows


RULE = {"metric": 'rolling_wait_mae_minutes', "operator": '<=', "threshold": 4.5,
        "success_action": 'assign_electronics_practice_helper_slots', "fallback_action": 'verify_practice_bench_wait_log'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }

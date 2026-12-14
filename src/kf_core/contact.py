"""BOT の起きてる／寝てる／不明の共通定義（2026-12-11）。

これは「接続中」の証明ではなく、最後に本人がハブへ触れてから
30分以内かだけを表す。接触時刻の実体は Store.overview() が返し、
表示側は判定を再発明しない。
"""

import math

CONTACT_ACTIONS = (
    "register_session",
    "post_message",
    "ack_message",
    "create_instruction",
    "update_instruction",
    "claim_instruction",
    "release_claim",
    "remember",
)
AWAKE_WITHIN_SECONDS = 1800
STALE_AFTER_SECONDS = 600
FUTURE_TOLERANCE_SECONDS = 60


def classify_contact(generated_at, last_contact_at, checked_at=None):
    """epoch 秒（float 可）から awake / sleep / unknown を返す。

    判定・照合の契約どおり、すべて秒へ切り捨ててから比べる。
    集計が無い、checked_at から見て10分より古い、接触記録が無い、
    接触時刻が60秒を超えて未来なら unknown。境界ちょうど30:00は awake。
    """
    if generated_at is None:
        return "unknown"
    generated = math.floor(float(generated_at))
    if checked_at is not None:
        if math.floor(float(checked_at)) - generated > STALE_AFTER_SECONDS:
            return "unknown"
    if last_contact_at is None:
        return "unknown"
    age = generated - math.floor(float(last_contact_at))
    if age < -FUTURE_TOLERANCE_SECONDS:
        return "unknown"
    age = max(0, age)
    return "awake" if age <= AWAKE_WITHIN_SECONDS else "sleep"

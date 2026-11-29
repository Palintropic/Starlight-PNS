# pns/runtime/exposure/projection.py — 已提交事件 → 角色观察
#
# 这一层唯一的职责是**删减**：把一条客观事件砍成"这个角色确实感知得到的
# 那一部分"。所以它是白名单式的 —— 每种事件类型显式列出哪些 payload 键
# 可以被感知，没列的一律不进观察。黑名单迟早会漏。
#
# 三类信息永远不进观察：
#
#   provenance      哪个模型生成的、Router 打了几分、是不是 OOC。
#                   架构文档 §15：系统过程不自动等于角色经验 —— 角色不该
#                   知道"我说的话被一个看不见的评估器打了 8 分"。
#   correlation/causation_id
#                   会话与因果链编号，系统侧簿记。
#   旁观者名单       channel / location 档里的 participants 是提交那一刻的
#                   在场快照；把它给出去等于告诉一个路人整个频道的成员表。
#
# 观察的 perceived.type 通常就是事件类型。唯一的例外是离场（FIX-46）：同一条
# character.location_changed 在出发地的人那里是另一件事，投影成感知类型
# character.departed —— 它不是 EventType，不能被提交；存档校验按
# pns.models.observation.PERCEIVED_EVENT_TYPES 把它对回移动事件。
from typing import Dict, Optional, Sequence, Tuple

from pns.models.event import (
    MOVE_ORIGIN_KEY,
    PICSHARE_EVENT_TYPES,
    Event,
    EventScope,
    EventType,
)
from pns.models.exposure import ExposureDecision, ExposureReason
from pns.models.observation import DEPARTED_PERCEIVED_TYPE, Observation

# 每种事件类型里，角色感知得到的 payload 键。没登记的类型给空元组 ——
# 新类型默认什么都不透出，要透出必须显式加一行。
_PERCEIVED_PAYLOAD_KEYS: Dict[EventType, Tuple[str, ...]] = {
    EventType.DIALOGUE_SPOKEN: ("text", "char_name"),
    EventType.MESSAGE_SENT: ("text", "char_name"),
    EventType.PRESENCE_JOINED_CHANNEL: (),
    EventType.PRESENCE_LEFT_CHANNEL: (),
    EventType.WORLD_TIME_ADVANCED: ("minutes",),
    EventType.CHARACTER_LOCATION_CHANGED: (),
    EventType.CHARACTER_ACTIVITY_CHANGED: ("activity",),
    # 权威操作本来就不会被曝光；这里显式登记为什么都不透出，防的是将来有人改了规则。
    EventType.WORLD_LOCATIONS_EXTENDED: (),
    EventType.WORLD_RESIDENT_ADMITTED: (),
    EventType.WORLD_GRANTS_EXTENDED: (),
    EventType.WORLD_SOCIAL_ACCOUNTS_EXTENDED: (),
    # WORLD-3 Picshare：写事件只有本人 SELF_ACTION 拿自观察，旁观者零观察；
    # 读事件 picshare.browsed 是 PRIVATE，只给 reader 本人，payload 已走严格白名单。
    EventType.PICSHARE_POSTED: ("post_id", "account_id", "text", "title"),
    EventType.PICSHARE_REPLIED: ("post_id", "account_id", "reply_to_post_id", "text"),
    EventType.PICSHARE_LIKED: ("target_post_id",),
    EventType.PICSHARE_BROWSED: ("seen_posts", "own_updates"),
}

# participants 只有在这两档里才表示"被点名的人"，也只有这两档的收件人
# 有资格知道同批收件人是谁。
_PARTICIPANT_VISIBLE_SCOPES = (EventScope.PRIVATE, EventScope.PARTICIPANT)


def _anchor(event: Event, decision: ExposureDecision) -> Dict:
    """这条观察里可以出现的"在哪"。

    角色只感知得到自己那条通道：从频道里听见的人不会因此知道说话的人
    坐在哪个房间；在同一个房间听见的人也不会因此知道对方开着哪个频道。
    """
    reason = decision.reason
    if reason is ExposureReason.SELF_ACTION:
        # 自己知道自己人在哪、往哪个频道说的。
        return {"location_id": event.location_id, "channel_id": event.channel_id}
    if reason is ExposureReason.CHANNEL_MEMBER:
        return {"channel_id": event.channel_id}
    if reason in (ExposureReason.SAME_LOCATION, ExposureReason.AUDIBLE_FROM):
        return {"location_id": event.location_id}
    if reason is ExposureReason.EXPLICIT_PARTICIPANT:
        if event.channel_id is not None:
            return {"channel_id": event.channel_id}
        return {"location_id": event.location_id}
    if reason is ExposureReason.PUBLIC_VISIBLE:
        if decision.detail.get("via") == "channel":
            return {"channel_id": event.channel_id}
        return {"location_id": event.location_id}
    return {}


def perceived_content(event: Event, decision: ExposureDecision) -> Dict:
    """构造这条观察里的可感知内容。"""
    if decision.reason is ExposureReason.DEPARTED_FROM:
        # 自己的白名单，不从普通移动投影改出来：那条路的默认锚点是目的地。
        return {
            "type": DEPARTED_PERCEIVED_TYPE,
            "actor_id": event.actor_id,
            "location_id": event.payload[MOVE_ORIGIN_KEY],
        }
    # WORLD-3 §4.2：Picshare 观察的 perceived 绝不携带 actor_id（避免与匿名 account_id 同框暴露实名）。
    if event.type in PICSHARE_EVENT_TYPES:
        perceived: Dict = {"type": event.type.value}
    else:
        perceived = {"type": event.type.value, "actor_id": event.actor_id}
    for key in _PERCEIVED_PAYLOAD_KEYS.get(event.type, ()):
        if key in event.payload:
            perceived[key] = event.payload[key]
    perceived.update(_anchor(event, decision))
    if event.scope in _PARTICIPANT_VISIBLE_SCOPES:
        perceived["participants"] = list(event.participants)
    return perceived


def observation_for(event: Event, decision: ExposureDecision) -> Optional[Observation]:
    """判定通过就生成观察，否则返回 None。

    判定和投影分成两步，是为了让"没曝光"这件事只有一种表达方式：没有观察。
    不存在"生成了一条标着未曝光的观察"这种中间态。
    """
    if decision.event_id != event.event_id:
        raise ValueError(
            f"决策 '{decision.event_id}' 与事件 '{event.event_id}' 不是同一条"
        )
    if not decision.exposed:
        return None
    return Observation(
        source_event_id=event.event_id,
        observer_id=decision.character_id,
        reason=decision.reason,
        observed_at=decision.evaluated_at,
        perceived=perceived_content(event, decision),
    )


def observations_for(
    event: Event, decisions: Sequence[ExposureDecision]
) -> Tuple[Observation, ...]:
    """一批判定里所有通过的那些的观察，顺序与判定顺序一致。"""
    made = (observation_for(event, decision) for decision in decisions)
    return tuple(observation for observation in made if observation is not None)

# pns/models/picshare_pack.py — Picshare 账号内容包加载、防泄漏校验与可执行频率上限
#
# 本模块只包含纯数据加载、静态校验与确定性频率上限判定，不依赖 runtime。
# 负责把 packs/pjsk/social/picshare_accounts.yaml 变成可执行的领域配置：
#
#   1. 静态防泄漏校验：pseudonymous 账号的 account_id / display_handle 严禁包含
#      任何住民的 character_id、日文名、中文名或常见别名（原作公开网名 K 除外）。
#   2. 匿名隔离校验：initial_follows 中严禁本人或同团成员关注 pseudonymous 账号。
#   3. 可执行频率上限：按 window_days + max_posts 判定账号或角色在滑动窗口内是否
#      已达发帖上限；超限直接拒绝发帖，不排队补发。
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional, Set, Tuple
import unicodedata
import yaml

from pns.models.picshare import (
    PicshareError,
    PicshareState,
    SocialAccount,
)

# 20 人实名/日文名/中文名/常用网名片段，用于静态拒绝 pseudonymous 匿名号泄密。
# 原作公开网名 "K" 由显式白名单放行。
PSEUDONYMOUS_EXEMPT_HANDLES = frozenset({"K"})

PJSK_RESIDENT_IDENTITY_TOKENS: Dict[str, Tuple[str, ...]] = {
    "ena": ("ena", "enanan", "shinonome", "東雲", "东云", "絵名", "绘名", "えなな", "えな"),
    "mizuki": ("mizuki", "akiyama", "暁山", "晓山", "瑞希", "みずき"),
    "kanade": ("kanade", "yoisaki", "宵崎", "奏", "かなで"),
    "mafuyu": ("mafuyu", "asahina", "朝比奈", "まふゆ", "真冬"),
    "minori": ("minori", "hanasato", "花里", "みのり", "实乃理"),
    "haruka": ("haruka", "kiritani", "桐谷", "遥", "はるか"),
    "airi": ("airi", "momoi", "桃井", "愛莉", "爱莉", "あいり"),
    "shizuku": ("shizuku", "hinomori", "日野森", "雫", "しずく"),
    "ichika": ("ichika", "hoshino", "星乃", "一歌", "いちか"),
    "saki": ("saki", "tenma", "天馬", "天马", "咲希", "さき"),
    "honami": ("honami", "mochizuki", "望月", "穂波", "穗波", "ほなみ"),
    "shiho": ("shiho", "hinomori", "日野森", "志歩", "志步", "しほ"),
    "kohane": ("kohane", "azusawa", "小豆沢", "小豆泽", "こはね", "心羽"),
    "an": ("shiraishi", "白石", "杏"),
    "akito": ("akito", "shinonome", "東雲", "东云", "彰人", "あきと"),
    "toya": ("toya", "aoyagi", "青柳", "冬弥", "とうや"),
    "tsukasa": ("tsukasa", "tenma", "天馬", "天马", "司", "つかさ"),
    "emu": ("emu", "otori", "鳳", "凤", "えむ", "笑梦"),
    "nene": ("nene", "kusanagi", "草薙", "寧々", "宁宁", "ねね"),
    "rui": ("rui", "kamishiro", "神代", "類", "类", "るい"),
}

PJSK_RESIDENT_UNITS: Dict[str, str] = {
    "ena": "25ji",
    "mizuki": "25ji",
    "kanade": "25ji",
    "mafuyu": "25ji",
    "minori": "mmj",
    "haruka": "mmj",
    "airi": "mmj",
    "shizuku": "mmj",
    "ichika": "leoneed",
    "saki": "leoneed",
    "honami": "leoneed",
    "shiho": "leoneed",
    "kohane": "vbs",
    "an": "vbs",
    "akito": "vbs",
    "toya": "vbs",
    "tsukasa": "wxs",
    "emu": "wxs",
    "nene": "wxs",
    "rui": "wxs",
}


class PicsharePackError(PicshareError):
    """Picshare 账号内容包不合法（防泄漏失败、隔离违规或频率上限非法）。"""


@dataclass(frozen=True)
class FrequencyCap:
    """滑动时间窗口内的最大发帖次数；超限直接丢弃，不排队补发。"""

    window_days: int
    max_posts: int

    def __post_init__(self) -> None:
        if isinstance(self.window_days, bool) or not isinstance(self.window_days, int) or self.window_days <= 0:
            raise PicsharePackError(f"window_days 必须是正整数，收到 {self.window_days!r}")
        if isinstance(self.max_posts, bool) or not isinstance(self.max_posts, int) or self.max_posts < 0:
            raise PicsharePackError(f"max_posts 必须是非负整数，收到 {self.max_posts!r}")

    @property
    def window(self) -> timedelta:
        return timedelta(days=self.window_days)

    @classmethod
    def from_dict(cls, payload: Mapping) -> "FrequencyCap":
        if not isinstance(payload, Mapping):
            raise PicsharePackError("frequency_cap 必须是字典")
        if "window_days" not in payload or "max_posts" not in payload:
            raise PicsharePackError("frequency_cap 缺少 window_days 或 max_posts")
        return cls(window_days=payload["window_days"], max_posts=payload["max_posts"])


@dataclass(frozen=True)
class PicshareAccountSpec:
    """内容包中的单条 Picshare 账号规格（含可执行频率上限与口吻备注）。"""

    account: SocialAccount
    frequency_cap: FrequencyCap
    per_character_caps: Mapping[str, FrequencyCap]
    voice_notes: str = ""

    def cap_for(self, character_id: str) -> FrequencyCap:
        return self.per_character_caps.get(character_id, self.frequency_cap)


@dataclass(frozen=True)
class PicshareAccountCatalog:
    """从内容包加载并校验后的 Picshare 账号目录。"""

    pack_id: str
    specs: Mapping[str, PicshareAccountSpec]
    grants: Mapping[str, Tuple[str, ...]]
    initial_follows: Mapping[str, Tuple[str, ...]]

    @property
    def accounts(self) -> Dict[str, SocialAccount]:
        return {aid: spec.account for aid, spec in self.specs.items()}

    def slice_for_residents(
        self, known_characters: Iterable[str]
    ) -> Tuple[Dict[str, SocialAccount], Dict[str, Set[str]], Dict[str, Set[str]]]:
        """按已入住住民名单裁剪出可装入 world.social_accounts_extended 的三张表。"""
        known = set(known_characters)
        sliced_grants: Dict[str, Set[str]] = {}
        needed_accounts: Set[str] = set()
        for cid in sorted(known):
            granted = set(self.grants.get(cid, ()))
            if granted:
                sliced_grants[cid] = granted
                needed_accounts.update(granted)
        sliced_follows: Dict[str, Set[str]] = {}
        for cid in sorted(known):
            followed = {
                aid for aid in self.initial_follows.get(cid, ()) if aid in needed_accounts
            }
            if followed:
                sliced_follows[cid] = followed
        sliced_accounts = {
            aid: self.specs[aid].account for aid in sorted(needed_accounts)
        }
        return sliced_accounts, sliced_grants, sliced_follows

    def post_cap_exceeded(
        self,
        picshare: PicshareState,
        character_id: str,
        account_id: str,
        now: datetime,
    ) -> bool:
        """判定 character_id 在 account_id 上是否已触达发帖频率上限。

        统计当前滑动窗口 [now - window, now] 内的主帖数（不含回复）：
        达到或超过 max_posts 即返回 True（直接丢弃，不排队补发）。
        """
        spec = self.specs.get(account_id)
        if spec is None:
            return False
        cap = spec.cap_for(character_id)
        if spec.frequency_cap.max_posts == 0 or cap.max_posts == 0:
            return True
        account_cutoff = now - spec.frequency_cap.window
        char_cutoff = now - cap.window
        # 账号总上限与个人上限分别按各自滑动窗口统计：任一达限即拒发。
        account_count = 0
        character_count = 0
        for post in picshare.posts.values():
            if post.reply_to_post_id is not None:
                continue
            if post.account_id != account_id:
                continue
            if post.created_at > now:
                continue
            if post.created_at >= account_cutoff:
                account_count += 1
            if post.author_character_id == character_id and post.created_at >= char_cutoff:
                character_count += 1
        if account_count >= spec.frequency_cap.max_posts:
            return True
        if character_count >= cap.max_posts:
            return True
        return False


def _nfkc_lower(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip().lower()


def pseudonymous_follow_forbidden(
    accounts: Mapping[str, SocialAccount],
    grants: Mapping[str, Iterable[str]],
    follower_id: str,
    target_account_id: str,
    *,
    resident_units: Mapping[str, str] = PJSK_RESIDENT_UNITS,
) -> Optional[str]:
    """检查 follower_id 关注 target_account_id 是否违反匿名账号隔离；合法返回 None。"""
    account = accounts.get(target_account_id)
    if account is None or account.identity_link != "pseudonymous":
        return None
    holders = {
        cid for cid, granted in grants.items() if target_account_id in granted
    }
    if follower_id in holders:
        return (
            f"匿名账号隔离违规：持有者 '{follower_id}' 不得关注自己的匿名账号 "
            f"'{target_account_id}'"
        )
    follower_unit = resident_units.get(follower_id)
    if follower_unit is not None:
        for holder in sorted(holders):
            if resident_units.get(holder) == follower_unit:
                return (
                    f"匿名账号隔离违规：同团成员 '{follower_id}' 不得关注 "
                    f"'{holder}' 的匿名账号 '{target_account_id}'"
                )
    return None


def pseudonymous_reply_forbidden(
    accounts: Mapping[str, SocialAccount],
    grants: Mapping[str, Iterable[str]],
    actor_id: str,
    replying_account_id: str,
    target_post_account_id: str,
    *,
    resident_units: Mapping[str, str] = PJSK_RESIDENT_UNITS,
) -> Optional[str]:
    """检查使用 replying_account_id 公开回复 target_post_account_id 是否违反匿名隔离。"""
    if replying_account_id == target_post_account_id:
        return None
    reply_acct = accounts.get(replying_account_id)
    target_acct = accounts.get(target_post_account_id)
    if reply_acct is None or target_acct is None:
        return None
    actor_unit = resident_units.get(actor_id)
    target_holders = {
        cid for cid, granted in grants.items() if target_post_account_id in granted
    }
    if reply_acct.identity_link == "pseudonymous":
        if actor_id in target_holders:
            return (
                f"匿名账号隔离违规：'{actor_id}' 不得用匿名账号 '{replying_account_id}' "
                f"公开回复自己的另一账号 '{target_post_account_id}'"
            )
        if actor_unit is not None:
            for holder in sorted(target_holders):
                if resident_units.get(holder) == actor_unit:
                    return (
                        f"匿名账号隔离违规：'{actor_id}' 不得用匿名账号 '{replying_account_id}' "
                        f"公开回复同团成员 '{holder}' 的账号 '{target_post_account_id}'"
                    )
    if target_acct.identity_link == "pseudonymous":
        if actor_id in target_holders:
            return (
                f"匿名账号隔离违规：'{actor_id}' 不得用其他账号 '{replying_account_id}' "
                f"公开回复自己的匿名账号 '{target_post_account_id}'"
            )
        if actor_unit is not None:
            for holder in sorted(target_holders):
                if resident_units.get(holder) == actor_unit:
                    return (
                        f"匿名账号隔离违规：同团成员 '{actor_id}' 不得公开回复 "
                        f"'{holder}' 的匿名账号 '{target_post_account_id}'"
                    )
    return None


def validate_pseudonymous_no_leak(
    account: SocialAccount,
    identity_tokens: Mapping[str, Tuple[str, ...]] = PJSK_RESIDENT_IDENTITY_TOKENS,
) -> None:
    """静态校验 pseudonymous 账号的 account_id 与 display_handle 不含任何实名线索（含 NFKC 归一化）。"""
    if account.identity_link != "pseudonymous":
        return
    if unicodedata.normalize("NFKC", account.display_handle).strip() in PSEUDONYMOUS_EXEMPT_HANDLES:
        handle_check = None
    else:
        handle_check = _nfkc_lower(account.display_handle)
    aid_lower = _nfkc_lower(account.account_id)
    for cid, tokens in identity_tokens.items():
        for token in tokens:
            needle = _nfkc_lower(token)
            if not needle:
                continue
            # 短双字母 token（如 "an"）按完整分词或精确相等检查，避免误伤普通英文词；
            # 3 字符以上英文或中文/日文字符做子串严格拒绝。
            if len(needle) <= 2 and needle.isascii():
                aid_parts = set(aid_lower.split("_"))
                if needle in aid_parts:
                    raise PicsharePackError(
                        f"pseudonymous 账号 account_id {account.account_id!r} "
                        f"泄漏了角色 '{cid}' 的身份标识 {token!r}"
                    )
                if handle_check is not None:
                    handle_parts = set(handle_check.replace("-", "_").split("_"))
                    if needle in handle_parts:
                        raise PicsharePackError(
                            f"pseudonymous 账号 display_handle {account.display_handle!r} "
                            f"泄漏了角色 '{cid}' 的身份标识 {token!r}"
                        )
            else:
                if needle in aid_lower:
                    raise PicsharePackError(
                        f"pseudonymous 账号 account_id {account.account_id!r} "
                        f"泄漏了角色 '{cid}' 的身份标识 {token!r}"
                    )
                if handle_check is not None and needle in handle_check:
                    raise PicsharePackError(
                        f"pseudonymous 账号 display_handle {account.display_handle!r} "
                        f"泄漏了角色 '{cid}' 的身份标识 {token!r}"
                    )


def load_picshare_accounts(
    path: Optional[Path] = None,
    *,
    identity_tokens: Mapping[str, Tuple[str, ...]] = PJSK_RESIDENT_IDENTITY_TOKENS,
    resident_units: Mapping[str, str] = PJSK_RESIDENT_UNITS,
) -> PicshareAccountCatalog:
    """从 YAML 加载并严格校验 Picshare 账号内容包。"""
    if path is None:
        path = (
            Path(__file__).resolve().parents[2]
            / "packs"
            / "pjsk"
            / "social"
            / "picshare_accounts.yaml"
        )
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise PicsharePackError("picshare_accounts.yaml 必须是字典")
    pack_id = raw.get("pack_id")
    if not isinstance(pack_id, str) or not pack_id:
        raise PicsharePackError("picshare_accounts.yaml 缺少 pack_id")

    raw_accounts = raw.get("accounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise PicsharePackError("picshare_accounts.yaml 缺少非空 accounts 列表")

    specs: Dict[str, PicshareAccountSpec] = {}
    for entry in raw_accounts:
        if not isinstance(entry, Mapping):
            raise PicsharePackError("accounts 项必须是字典")
        account = SocialAccount.from_dict(entry)
        if account.account_id in specs:
            raise PicsharePackError(f"重复的 account_id: {account.account_id!r}")
        validate_pseudonymous_no_leak(account, identity_tokens=identity_tokens)
        cap = FrequencyCap.from_dict(entry.get("frequency_cap"))
        raw_per_char = entry.get("per_character_caps") or {}
        if not isinstance(raw_per_char, Mapping):
            raise PicsharePackError(f"账号 {account.account_id!r} 的 per_character_caps 必须是字典")
        per_char = {
            str(cid): FrequencyCap.from_dict(cfg) for cid, cfg in raw_per_char.items()
        }
        specs[account.account_id] = PicshareAccountSpec(
            account=account,
            frequency_cap=cap,
            per_character_caps=per_char,
            voice_notes=str(entry.get("voice_notes") or ""),
        )

    raw_grants = raw.get("grants")
    if not isinstance(raw_grants, Mapping):
        raise PicsharePackError("picshare_accounts.yaml 缺少 grants 映射")
    grants: Dict[str, Tuple[str, ...]] = {}
    account_owners: Dict[str, Set[str]] = {}
    for cid, aids in raw_grants.items():
        if not isinstance(cid, str) or not cid:
            raise PicsharePackError(f"grants 键必须是非空角色 ID: {cid!r}")
        if not isinstance(aids, list):
            raise PicsharePackError(f"grants[{cid!r}] 必须是列表")
        cleaned = []
        for aid in aids:
            if aid not in specs:
                raise PicsharePackError(f"grants[{cid!r}] 引用了未知账号: {aid!r}")
            cleaned.append(aid)
            account_owners.setdefault(aid, set()).add(cid)
        grants[cid] = tuple(dict.fromkeys(cleaned))

    raw_follows = raw.get("initial_follows") or {}
    if not isinstance(raw_follows, Mapping):
        raise PicsharePackError("initial_follows 必须是映射")
    initial_follows: Dict[str, Tuple[str, ...]] = {}
    for cid, aids in raw_follows.items():
        if not isinstance(cid, str) or not cid:
            raise PicsharePackError(f"initial_follows 键必须是非空角色 ID: {cid!r}")
        if not isinstance(aids, list):
            raise PicsharePackError(f"initial_follows[{cid!r}] 必须是列表")
        cleaned = []
        follower_unit = resident_units.get(cid)
        for aid in aids:
            if aid not in specs:
                raise PicsharePackError(f"initial_follows[{cid!r}] 引用了未知账号: {aid!r}")
            acct = specs[aid].account
            if acct.identity_link == "pseudonymous":
                owners = account_owners.get(aid, set())
                owner_units = {resident_units.get(o) for o in owners}
                if cid in owners or (follower_unit is not None and follower_unit in owner_units):
                    raise PicsharePackError(
                        f"匿名隔离违规：'{cid}' 不能在 initial_follows 中关注匿名号 {aid!r}"
                    )
            cleaned.append(aid)
        initial_follows[cid] = tuple(dict.fromkeys(cleaned))

    return PicshareAccountCatalog(
        pack_id=pack_id,
        specs=specs,
        grants=grants,
        initial_follows=initial_follows,
    )


__all__ = [
    "PJSK_RESIDENT_IDENTITY_TOKENS",
    "PJSK_RESIDENT_UNITS",
    "PSEUDONYMOUS_EXEMPT_HANDLES",
    "FrequencyCap",
    "PicshareAccountCatalog",
    "PicshareAccountSpec",
    "PicsharePackError",
    "load_picshare_accounts",
    "validate_pseudonymous_no_leak",
]

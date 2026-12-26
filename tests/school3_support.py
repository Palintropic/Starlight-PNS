"""SCHOOL-3 之前的作息：同一份内容快照，只把到校段换回学校公共节点。

给模拟阶段 B 之前的世界用（生产在阶段 A 之后、阶段 B 之前就是这个样子）。
"""

import dataclasses

from pns.world.rhythm import DailyRhythm

SCHOOL_NODE = {
    "miyamasuzaka_2d": "miyamasuzaka_girls",
    "miyamasuzaka_3b": "miyamasuzaka_girls",
    "miyamasuzaka_3e": "miyamasuzaka_girls",
    "miyamasuzaka_courtyard": "miyamasuzaka_girls",
    "kamiyama_2b": "kamiyama_high",
    "kamiyama_3d_evening": "kamiyama_high",
}


def before_school3_rhythms(registry):
    def old(segments):
        return segments and tuple(
            dataclasses.replace(s, location_id=SCHOOL_NODE.get(s.location_id, s.location_id))
            for s in segments
        )

    characters = {}
    for cid, content in registry.characters.items():
        rhythm = content.rhythm
        if rhythm is not None:
            content = dataclasses.replace(
                content,
                rhythm=DailyRhythm(
                    character_id=rhythm.character_id,
                    segments=old(rhythm.segments),
                    rest_day_segments=old(rhythm.rest_day_segments),
                ),
            )
        characters[cid] = content
    return dataclasses.replace(registry, characters=characters)

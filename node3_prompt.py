"""节点③：提示词与参考绑定 + 全部生成设置（音频、采样器、调度器、步数、种子）+ 底部预览。

把 ①② 传下来的模型、参考视频帧、角色/物品图、场景图喂给原生 MiniMax H3
ReferenceToVideo（ref2va），生成正向条件与音视频 latent；可选再用 AddGuide 钉住首/尾帧。
节点底部会显示一张「参考绑定预览图」，用来确认替换关系真的对上了。
"""

import torch
from comfy_api.latest import io, ui
from comfy_extras.nodes_minimax_h3 import (
    MiniMaxH3ReferenceToVideo,
    MiniMaxH3AddGuide,
)
import comfy.samplers

from .common import (
    H3_ONEWIRE,
    CANVAS_MULTIPLE,
    fit_size,
    resize_frames,
    snap_multiple,
    snap_up_frames,
    human_note,
    build_montage,
    report_progress,
    StageTimer,
)

SAMPLERS = list(comfy.samplers.KSampler.SAMPLERS)
SCHEDULERS = list(comfy.samplers.KSampler.SCHEDULERS)

MODES = ["换人+换场景", "只换人物(保留原场景)", "只换场景(保留原人物)", "只重绘风格与光线"]
PROMPT_STYLES = ["官方叙事式(Viggle·描述成片)", "六段式(质量优先·建议16步)", "平铺(速度优先·8步稳)"]
GUIDES = ["不使用引导帧", "引导首帧(参考视频第0帧)", "引导尾帧(参考视频最后帧)"]
PROMPT_MODES = ["自动模板(推荐)", "自定义提示词"]
AUDIO_MODES = ["保留源音轨(推荐)", "重新生成音频", "静音"]


def _pic(i):
    return "<Picture %d>" % i


# 身份锁定（移植自旧版 CSR）：压制 ref2va 时序漂移导致的人物回跳
_IDENTITY_LOCK = (
    "Identity fidelity lock: each replacement identity must stay recognisably the same person as its own "
    "reference picture - same face shape, eyes, nose, mouth, jaw line, hairstyle, skin tone and clothing, "
    "in every single frame. Never invent a new face and never blend two references into one face. "
    "The source person must be fully deleted: none of the source face shape, eyes, nose, mouth, jaw line, "
    "hairstyle, skin tone or clothing may remain anywhere in the video, and the reference picture always "
    "wins whenever it and <Video 1> disagree about a face."
)
_PERSON_COUNT_LOCK = (
    "Person count lock: exactly %d distinct source people must be replaced by exactly %d distinct replacement "
    "identities. Do not merge two targets, omit the less prominent target, duplicate one identity, or replace "
    "only the main character."
)
# 人数跟随源视频（单→双人等人数随时间变化的场景）：人数按源视频每一时刻为准，不删人、不加人
_PERSON_COUNT_FOLLOWS = (
    "Person count follows %s: the number of people on screen at every moment must stay exactly the same as in "
    "%s at that moment. If one person is on screen, show one person with the replacement appearance; if two "
    "people are on screen, show two people with the replacement appearance; when multiple people are on screen "
    "at the same time, map them to the reference characters in the order the people appear in %s. Never delete "
    "a person who exists in %s, and never add a person who does not exist in %s."
)
# 场景锁定（移植自旧版 CSR nodes.py 强场景锁）：压制"人物换了、场景没换/只换了一半"
# 首句为 MiniMax 官方 ref2va 提示词结构（Reference Role 分工）：源视频只提供动作/时序/运镜，不提供环境
_SCENE_LOCK = (
    "Reference roles: <Video 1> supplies only body motion, performance timing and camera movement - "
    "it supplies no environment, no background and no lighting. "
    "%s is the complete replacement environment, not a person. It is the mandatory and sole source for the "
    "environment, not a style, colour or relighting reference. Delete all walls, floors, ceilings, windows, "
    "furniture, decor, room layout, materials and lighting patterns from %s; do not recolour, blur, partially "
    "retouch or blend the old scene. Do not bring any person from %s into the result. The subject replacements "
    "and this complete environment replacement are simultaneous mandatory edits - do not replace only the "
    "people, do not replace only the scene, and do not treat either task as optional."
)
# 首帧服从锁：压制"第一帧还是原人物/原背景"（ref2va 对参考视频首帧锚定很强）
_FIRST_FRAME_LOCK = (
    "First-frame compliance lock: from the very first frame of the generated video the replacements must "
    "already be in effect - the first frame must not show any source person or any part of the source "
    "environment, and the replacement must hold in every frame that follows."
)
# 只换场景专用：人物保留 + 首帧环境服从（通用首帧锁的"不得出现源人物"与人物保留模式矛盾）
_PERSON_PRESERVE_LOCK = (
    "Identity preservation lock: every person keeps the exact same face, hair, body shape, clothing, "
    "expression and movement as in <Video 1> in every single frame - no identity change and no appearance "
    "transfer from any reference picture. The scene reference is an environment source only: it must never "
    "alter, replace or restyle any person in the video."
)
_FIRST_FRAME_LOCK_SCENE_ONLY = (
    "First-frame compliance lock: from the very first frame of the generated video the new environment must "
    "already be in effect - the first frame must not contain any wall, floor, furniture, decor or lighting "
    "pattern of the source environment, while every person is preserved exactly as in <Video 1>, and the "
    "new environment must hold in every frame that follows."
)


def _build_flat_template(mode, has_video, char_pics, scene_pics, video_tag):
    """平铺式模板（实测 8 步即可从第 0 帧完成替换）+ 四把锁。"""
    if not char_pics and not scene_pics:
        return ""
    chars = " + ".join([_pic(i) for i in char_pics]) if char_pics else ""
    scenes = " + ".join([_pic(i) for i in scene_pics]) if scene_pics else ""

    if not has_video:
        parts = []
        if chars:
            parts.append("Generate a video of the character from %s, keeping this character's face, hair, hairstyle, skin tone, body proportions and clothing exactly consistent with %s." % (chars, chars))
        if scenes:
            parts.append("Place the whole scene in the environment of %s, matching its background, lighting and atmosphere." % scenes)
        if mode == "只换场景(保留原人物)" and chars and scenes:
            parts.append("The character walks and acts naturally inside this environment.")
        parts.append("Natural motion, consistent identity across all frames, no flicker, no face morphing.")
        return " ".join(parts)

    if mode == "换人+换场景":
        if len(char_pics) >= 2:
            mapping = ", ".join(["person %d -> %s" % (i + 1, _pic(i + 1)) for i in range(len(char_pics))])
            s = ("Replace every person that appears in %s - however many people are on screen at any moment - "
                 "with the reference characters. Character mapping (in the same order the people appear in %s): %s. "
                 "Strictly keep each new character's face, hair, hairstyle, skin tone, body proportions and clothing identical to its own reference picture in every frame. "
                 % (video_tag, video_tag, mapping))
            s += _PERSON_COUNT_FOLLOWS % (video_tag, video_tag, video_tag, video_tag, video_tag) + " "
        else:
            s = ("Replace every person that appears in %s - however many people are on screen at any moment - "
                 "with the same character shown in %s. "
                 "Strictly keep the new character's face, hair, hairstyle, skin tone, body proportions and clothing identical to %s in every frame. "
                 % (video_tag, chars, chars))
            s += _PERSON_COUNT_FOLLOWS % (video_tag, video_tag, video_tag, video_tag, video_tag) + " "
        s += _IDENTITY_LOCK + " "
        if scenes:
            s += _SCENE_LOCK % (scenes, video_tag, scenes) + " "
            s += ("The characters' positions, scale, poses, gestures, the framing and the camera movement must stay exactly the same as %s - "
                  "only the world around them changes to the new environment. "
                  "Keep the new environment stable and consistent from the first frame to the last frame. " % video_tag)
        s += _FIRST_FRAME_LOCK + " "
        s += ("Preserve the exact action, pose, gestures, timing, camera movement and framing of %s throughout the whole video. "
              "Light the new character to match the new environment. No flicker, no identity drift, never add a person who does not exist in %s." % (video_tag, video_tag))
        return s

    if mode == "只换人物(保留原场景)":
        if len(char_pics) >= 2:
            mapping = ", ".join(["person %d -> %s" % (i + 1, _pic(i + 1)) for i in range(len(char_pics))])
            head = ("Replace every person that appears in %s - however many people are on screen at any moment - "
                    "with the reference characters. Character mapping (in the same order the people appear in %s): %s. "
                    "Strictly keep each new character's face, hair, hairstyle, skin tone, body proportions and clothing identical to its own reference picture in every frame. "
                    % (video_tag, video_tag, mapping))
            head += _PERSON_COUNT_FOLLOWS % (video_tag, video_tag, video_tag, video_tag, video_tag) + " "
        else:
            head = ("Replace every person that appears in %s - however many people are on screen at any moment - "
                    "with the character shown in %s. "
                    "Keep the new character's face, hair and clothing identical to %s in every frame, from the very first frame. " % (video_tag, chars, chars))
            head += _PERSON_COUNT_FOLLOWS % (video_tag, video_tag, video_tag, video_tag, video_tag) + " "
        return (head + _IDENTITY_LOCK + " " + _FIRST_FRAME_LOCK + " " +
                "Keep the original background, environment, props, lighting, colour grade, composition and camera movement of %s unchanged. "
                "Preserve the exact action, pose, gestures and timing of %s. "
                "Blend the new characters seamlessly into the original scene, matching its light and shadows. "
                "No flicker, no identity drift, never add a person who does not exist in %s." % (video_tag, video_tag, video_tag))

    if mode == "只换场景(保留原人物)":
        scene_lock = (_SCENE_LOCK % (scenes, video_tag, scenes) + " ") if scenes else ""
        scene_only = ("%s is the sole environment authority: the environment visible in %s is discarded entirely - "
                      "%s is used only as the motion, gesture, timing and performance reference. Every wall, floor, "
                      "ceiling, window, furniture, prop, material and lighting pattern of the result must match %s "
                      "exactly. " % (scenes, video_tag, video_tag, scenes)) if scenes else ""
        return ("Identity preservation lock: keep the person from %s exactly the same - same face, hair, body, "
                "clothing, expression and movement in every frame. The scene reference is an environment source "
                "only: it must never alter, replace or restyle any person. "
                "%s%s"
                "The characters' positions, poses, gestures, framing and camera movement must stay exactly the same as %s. "
                "Keep the new environment stable and consistent from the first frame to the last frame. "
                "%s"
                "Relight the preserved character to match the new environment. No flicker, no identity drift."
                % (video_tag, scene_only, scene_lock, video_tag, _FIRST_FRAME_LOCK_SCENE_ONLY + " "))

    # 只重绘风格与光线
    ref = scenes if scenes else chars
    return ("Restyle %s to match the look of %s: copy its colour grade, texture, lighting and atmosphere, "
            "while preserving the people, action, timing, composition and camera movement of %s. No flicker, no identity drift."
            % (video_tag, ref, video_tag))


def _build_narrative_template(mode, has_video, char_pics, scene_pics, video_tag, keep_audio=True):
    """Viggle Remake 官方叙事式（PROMPTING.md 规范）：
    六段全部用陈述句描述"完成后的视频"，不对模型下指令
    （官方：Describe the finished video, don't write instructions to the model）。
    retention_analysis 只写要保留的内容（官方：该段会被字面执行）。
    """
    if not char_pics and not scene_pics:
        return ""
    chars = " + ".join(_pic(i) for i in char_pics) if char_pics else ""
    scenes = " + ".join(_pic(i) for i in scene_pics) if scene_pics else ""
    n_people = len(char_pics)
    person_swap = mode in ("换人+换场景", "只换人物(保留原场景)")
    scene_swap = mode in ("换人+换场景", "只换场景(保留原人物)") and bool(scene_pics)

    if not has_video:
        parts = []
        if chars:
            parts.append("The video features the character from %s, with the same face, hairstyle, body "
                         "proportions, outfit and art style as %s." % (chars, chars))
        if scenes:
            parts.append("The entire video takes place in the environment of %s, with its room layout, "
                         "furniture, materials and lighting." % scenes)
        parts.append("The motion is natural and the identity stays consistent in every frame.")
        return " ".join(parts)

    out = []
    # ---- 1. subject_definitions：陈述每个参考素材在成片中的角色 ----
    sd = ["subject_definitions:"]
    sd.append("<Video 1> is the source performance clip. It contributes the body motion, action timing, "
              "gestures, camera movement and framing of the finished video.")
    for i in range(n_people):
        if person_swap:
            sd.append("<Subject %d> is on-screen person %d in the finished video, with the face, hairstyle, "
                      "body proportions, outfit and art style of %s." % (i + 1, i + 1, _pic(char_pics[i])))
        else:
            sd.append("<Subject %d> is person %d of <Video 1>, appearing unchanged in the finished video "
                      "with the same face, hairstyle, body and clothing as in the source clip." % (i + 1, i + 1))
    if scene_swap:
        sd.append("<Subject %d> is the location of the finished video: the room from %s, with its walls, "
                  "floor, furniture, decor, materials and lighting." % (n_people + 1, scenes))
    if keep_audio:
        sd.append("<Audio 1> is the original soundtrack of <Video 1>, heard unchanged in the finished video.")
    out.append("\n".join(sd))

    # ---- 2. summary：一句话描述成片（组合模式环境先行）----
    if person_swap and scene_swap:
        brief = "a performance taking place in the room from %s, where the people from the reference character images perform the source clip's actions" % scenes
    elif person_swap:
        brief = "the people from the reference character images performing the source clip's actions in the original location of <Video 1>"
    elif scene_swap:
        brief = "the original people of <Video 1> performing their actions in the room from %s" % scenes
    else:
        brief = "the original people of <Video 1> performing their actions, with the colour grade, lighting and atmosphere of the references"
    out.append("summary:\nThe finished video shows %s. The motion, timing and camera work match "
               "<Video 1> from the first frame to the last." % brief)

    # ---- 3. retention_analysis：只写要保留的（官方：字面执行）----
    ra = ["retention_analysis:"]
    if mode == "换人+换场景":
        ra.append("Retained from <Video 1>: the body motion, action timing, gestures, camera movement, "
                  "framing and cut structure.")
    elif scene_swap:
        ra.append("Retained from <Video 1>: the people's identities, faces, hairstyles, outfits, body motion, "
                  "action timing, gestures, camera movement, framing and cut structure.")
    else:
        ra.append("Retained from <Video 1>: the environment, lighting, props, composition, body motion, "
                  "action timing, gestures, camera movement, framing and cut structure.")
    if keep_audio:
        ra.append("Retained from <Audio 1>: the full original soundtrack, synchronized with the picture.")
    out.append("\n".join(ra))

    # ---- 4. detailed_description：陈述目标画面，逐帧一致（组合模式环境先行）----
    dd = ["detailed_description:"]
    if person_swap:
        person_line = ("Every person on screen is the reference character: their faces, hairstyles, outfits and "
                       "art style come from %s. One person in the source appears as one person here; two people "
                       "in the source appear as the same two reference characters, in the same positions and "
                       "performing the same actions." % chars)
    else:
        person_line = ("The people on screen are the original people of <Video 1>, identical in face, hairstyle, "
                       "outfit and body shape, performing the same actions with the same expressions.")
    if scene_swap:
        scene_line = ("The location is the room from %s in every frame: the same walls, floor, furniture, decor "
                      "and lighting as that picture. The room's distinctive wall decor and furniture from %s "
                      "are clearly visible throughout. None of the source room's walls, curtains, windows or "
                      "furniture appear. The camera moves through this new room with the same framing and "
                      "angles as <Video 1>." % (scenes, scenes))
    else:
        scene_line = "The location, background, lighting and props are those of <Video 1>, unchanged in every frame."
    if person_swap and scene_swap:
        dd.append(scene_line)
        dd.append("In this room, " + person_line[0].lower() + person_line[1:])
    else:
        dd.append(person_line)
        dd.append(scene_line)
    dd.append("From the first frame to the last, the picture stays consistent: the same characters, the same "
              "location, the same lighting, no appearance changes between frames.")
    out.append("\n".join(dd))

    # ---- 5/6. 声景与配乐 ----
    out.append("overall_soundscape:\n" + (
        "The original dialogue, ambience and sound effects of <Video 1> are heard, synchronized with the "
        "actions on screen." if keep_audio else "The video is silent."))
    out.append("non_diegetic_music:\n" + (
        "No music is added beyond what the source soundtrack contains." if keep_audio else "No music."))
    return "\n\n".join(out)


def build_template(mode, has_video, char_pics, scene_pics, video_tag,
                   keep_audio=True, continuation=0, style=None):
    """按提示词格式选项生成英文指令：
    - 六段式（Viggle-Remake PROMPTING.md 规范）：指令系统化，但实测需 ≥16 步
      才能从第 0 帧完成替换（8 步时开头第一秒保留原人物）；
    - 平铺：早期版本同款结构，8 步即可从第 0 帧完成替换，速度最快。
    """
    if style and style.startswith("平铺"):
        return _build_flat_template(mode, has_video, char_pics, scene_pics, video_tag)
    if style and style.startswith("官方叙事式"):
        return _build_narrative_template(mode, has_video, char_pics, scene_pics, video_tag,
                                         keep_audio=keep_audio)
    if not char_pics and not scene_pics:
        return ""
    chars = " + ".join([_pic(i) for i in char_pics]) if char_pics else ""
    scenes = " + ".join([_pic(i) for i in scene_pics]) if scene_pics else ""

    if not has_video:
        # 无参考视频：没有 <Video 1> 锚，退化为图生视频指令（不套六段式）
        parts = []
        if chars:
            parts.append("Generate a video of the character from %s, keeping this character's face, hair, hairstyle, skin tone, body proportions and clothing exactly consistent with %s." % (chars, chars))
        if scenes:
            parts.append("Place the whole scene in the environment of %s, matching its background, lighting and atmosphere." % scenes)
        if mode == "只换场景(保留原人物)" and chars and scenes:
            parts.append("The character walks and acts naturally inside this environment.")
        parts.append("Natural motion, consistent identity across all frames, no flicker, no face morphing.")
        return " ".join(parts)

    n_people = len(char_pics)
    subj_chars = ["<Subject %d>" % (i + 1) for i in range(n_people)]
    subj_scene = "<Subject %d>" % (n_people + 1) if scene_pics else ""

    # ---- 1. subject_definitions ----
    sd = ["subject_definitions:"]
    for i in range(n_people):
        if mode == "只换场景(保留原人物)":
            sd.append("<Subject %d> is the identity anchor of person %d of <Video 1>, defined by %s: it is NOT a "
                      "replacement source. That person keeps their own face, hairstyle, body and clothing exactly "
                      "as they appear in <Video 1> in every frame." % (i + 1, i + 1, _pic(char_pics[i])))
        else:
            sd.append("<Subject %d> is replacement character %d, defined by %s: its face, hairstyle, skin tone, "
                      "body proportions and clothing are the mandatory appearance source."
                      % (i + 1, i + 1, _pic(char_pics[i])))
    if scene_pics:
        sd.append("%s is the replacement environment, defined by %s: its room layout, walls, floors, furniture, "
                  "materials, props and lighting are the mandatory environment source, not a style or relighting "
                  "reference. The result environment must match %s exactly."
                  % (subj_scene, _pic(scene_pics[0]), _pic(scene_pics[0])))
    sd.append("<Video 1> is the source video: its motion, action timing, gestures, camera movement and framing "
              "are fully retained; its people and/or environment are replaced as defined below.")
    if keep_audio:
        sd.append("<Audio 1> is the original synchronized audio of <Video 1>, fully copied as the final audio track.")

    # ---- 2. summary ----
    if mode == "换人+换场景":
        brief = "every person is replaced by the reference characters and the entire environment is rebuilt from the scene reference"
    elif mode == "只换人物(保留原场景)":
        brief = "every person is replaced by the reference characters while the original environment is fully retained"
    elif mode == "只换场景(保留原人物)":
        brief = "the entire environment is rebuilt from the scene reference while the people and their performance are fully retained"
    else:
        brief = "the colour grade, texture, lighting and atmosphere are restyled from the references while the people, action and camera work are fully retained"
    summary_line = ("[video editing%s] The target video is an edited version of <Video 1>: %s, "
                    "with the motion, timing and camera work of <Video 1> kept from the first frame to the last."
                    % (" + audio reuse" if keep_audio else "", brief))

    # ---- 3. retention_analysis ----
    ra = ["retention_analysis:"]
    if mode == "换人+换场景":
        ra.append("<Video 1>: partially_preserved - motion, action timing, gestures, camera movement, framing and "
                  "cut structure are retained; the identities of its people and its environment are replaced.")
    elif mode == "只换人物(保留原场景)":
        ra.append("<Video 1>: partially_preserved - the environment, lighting, props, composition and camera "
                  "movement are fully retained; the identities of its people are replaced.")
    elif mode == "只换场景(保留原人物)":
        ra.append("<Video 1>: partially_preserved - the people, their motion, timing and the camera movement are "
                  "fully retained; the environment is replaced.")
    else:
        ra.append("<Video 1>: partially_preserved - people, motion, timing, composition and camera movement are "
                  "fully retained; only colour grade, texture, lighting and atmosphere are restyled.")
    for i in range(n_people):
        if mode in ("换人+换场景", "只换人物(保留原场景)"):
            ra.append("<Subject %d> (appears throughout [Shot 1]): attribute_transfer - the appearance of %s is "
                      "transferred onto person %d of <Video 1>; the source identity of that person is fully deleted."
                      % (i + 1, _pic(char_pics[i]), i + 1))
        elif mode == "只换场景(保留原人物)":
            ra.append("<Subject %d> (appears throughout [Shot 1]): identity_anchor - used only to keep person %d "
                      "of <Video 1> unchanged; it is not a replacement source." % (i + 1, i + 1))
        else:
            ra.append("<Subject %d> (appears throughout [Shot 1]): weak_reference - only broad style, colour and "
                      "lighting atmosphere are retained." % (i + 1))
    if scene_pics:
        if mode == "只重绘风格与光线":
            ra.append("%s (appears throughout [Shot 1]): weak_reference - only colour grade, texture and lighting "
                      "atmosphere are retained." % subj_scene)
        else:
            ra.append("%s (appears throughout [Shot 1]): attribute_transfer - the environment of %s replaces the "
                      "entire environment of <Video 1>." % (subj_scene, _pic(scene_pics[0])))
    if keep_audio:
        ra.append("<Audio 1>: fully_copy - reused as the complete final audio track with the original dialogue timing.")

    # ---- 4. detailed_description ----
    dd = ["detailed_description:",
          "The target video keeps the exact action, poses, gestures, timing, camera movement and framing of "
          "<Video 1>, with only the defined replacements applied on top."]
    if mode in ("换人+换场景", "只换人物(保留原场景)"):
        if n_people >= 2:
            mapping = ", ".join(["person %d -> %s" % (i + 1, subj_chars[i]) for i in range(n_people)])
            dd.append("Replace every person that appears in <Video 1>, however many people are on screen at any "
                      "moment, with the reference characters, in the same order the people appear: %s." % mapping)
            dd.append(_PERSON_COUNT_FOLLOWS % ("<Video 1>", "<Video 1>", "<Video 1>", "<Video 1>", "<Video 1>"))
        elif n_people == 1:
            dd.append("Replace every person that appears in <Video 1>, however many people are on screen at any "
                      "moment, with %s: every on-screen person must match the appearance of %s." % (subj_chars[0], subj_chars[0]))
            dd.append(_PERSON_COUNT_FOLLOWS % ("<Video 1>", "<Video 1>", "<Video 1>", "<Video 1>", "<Video 1>"))
    if mode == "只换场景(保留原人物)":
        dd.append("Keep every person from <Video 1> exactly the same - same face, hair, body, clothing and movement.")
    if mode == "换人+换场景" and scene_pics:
        dd.append(_SCENE_LOCK % (subj_scene, video_tag, subj_scene))
    elif mode == "只换场景(保留原人物)" and scene_pics:
        dd.append(_SCENE_LOCK % (subj_scene, video_tag, subj_scene))
        dd.append("The environment visible in <Video 1> is discarded entirely: <Video 1> is used only as the "
                  "motion, gesture, timing and performance reference, and must not contribute any wall, floor, "
                  "furniture, prop or lighting to the result. Every wall, floor, ceiling, window, furniture, "
                  "prop, material and lighting pattern of the result must come from %s and match it exactly."
                  % _pic(scene_pics[0]))
    elif mode == "只换人物(保留原场景)":
        dd.append("Keep the original background, environment, props, lighting, colour grade, composition and camera "
                  "movement of <Video 1> unchanged; blend the new characters seamlessly into the original scene, "
                  "matching its light and shadows.")
    elif mode == "只重绘风格与光线":
        ref = subj_scene if scene_pics else (subj_chars[0] if n_people else "")
        if ref:
            dd.append("Restyle <Video 1> to match the look of %s: copy its colour grade, texture, lighting and "
                      "atmosphere without changing identities, layout or motion." % ref)
    if mode in ("换人+换场景", "只换人物(保留原场景)"):
        dd.append(_IDENTITY_LOCK)
    else:
        # 只换场景 / 只重绘：没有人物参考图，身份锁的"源人物必须删除"会与人物保留指令打架
        dd.append(_PERSON_PRESERVE_LOCK)
    if mode == "只换场景(保留原人物)":
        dd.append(_FIRST_FRAME_LOCK_SCENE_ONLY)
    else:
        dd.append(_FIRST_FRAME_LOCK)
    dd.append("The characters' positions, scale, poses, gestures, framing and camera movement stay exactly the same "
              "as <Video 1>; no flicker, no identity drift, never add a person who does not exist in <Video 1>; "
              "preserve the original dialogue and singing timing.")
    if mode == "换人+换场景":
        dd.append("Light the new characters to match the new environment.")
    elif mode == "只换场景(保留原人物)":
        dd.append("Relight the preserved characters to match the new environment.")
    if continuation > 0:
        dd.append("This segment continues directly from the end of the previous segment: its first %d frames are "
                  "guide frames showing the approved environment, lighting, colour and character positions already "
                  "established there. Start exactly from these guide frames, continue the action seamlessly, and "
                  "keep the same environment, lighting, colour and character positions for the whole segment."
                  % continuation)

    # ---- 5/6. 声音 ----
    if keep_audio:
        osc = ("All original sounds of <Video 1> are fully copied, including dialogue, ambience and Foley; the "
               "replaced characters speak with the original voices.")
    else:
        osc = "N/A"

    return "\n".join(sd + ["summary:", summary_line] + ra + dd +
                     ["overall_soundscape:", osc, "non_diegetic_music:", "N/A"])


class AICG3DPromptStage(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="AICG3DPromptStage",
            display_name="③ 提示词·参考绑定·生成设置",
            category="AICG3D-CSR/人物场景替换",
            description=(
                "组装 <Video 1>/<Picture i>/<Audio 1> 参考指令（H3 没有 negative，也没有 cfg），"
                "并在这里设置音频处理、参考图尺寸、采样步数、采样器、调度器与种子。"
                "节点底部显示参考绑定预览图，运行时会显示进度。"
            ),
            inputs=[
                H3_ONEWIRE.Input("bundle", display_name="任务数据包"),
                io.Combo.Input("mode", options=MODES, default=MODES[0],
                               display_name="替换模式", tooltip="决定自动模板怎么写。"),
                io.Combo.Input("prompt_mode", options=PROMPT_MODES, default=PROMPT_MODES[0],
                               display_name="提示词方式",
                               tooltip="自动模板会按你实际给的参考图数量生成英文指令；自定义则完全用下面的原文。"),
                io.Combo.Input("prompt_style", options=PROMPT_STYLES, default=PROMPT_STYLES[0],
                               display_name="提示词格式",
                               tooltip=("六段式：Viggle-Remake PROMPTING.md 规范结构，指令更系统，**实测需要 16 步以上**"
                                        "——8 步时开头第一秒会保留原人物（同种子 A/B 实测结论）。"
                                        "平铺：早期版本同款结构，8 步即可从第 0 帧完成替换，速度最快。"
                                        "两种格式都内置身份锁/人数锁/场景锁/首帧锁。")),
                io.String.Input("prompt", multiline=True, dynamic_prompts=True, display_name="自定义提示词", default=(
                    "Replace the person in <Video 1> with the character shown in <Picture 1>. "
                    "Keep the new character's face, hair and clothing identical to <Picture 1> in every frame, from the very first frame. "
                    "Move the whole scene into the environment of <Picture 2>. "
                    "Preserve the action, timing, camera movement and framing of <Video 1>. No flicker, no identity drift."
                ), tooltip=("提示词方式=自定义 时使用。标签编号要和参考顺序一致：先所有图片(<Picture i>)，再 <Video 1>"
                            "（它的声音是 <Audio 1>，写在 <Video 1> 前面）。")),
                io.String.Input("prompt_extra", multiline=True, dynamic_prompts=True, display_name="补充提示词", default="",
                                tooltip="追加到自动模板后面的补充说明（镜头语言、服装、情绪、触发词、禁止项等）。"),
                io.Combo.Input("guide_frame", options=GUIDES, default=GUIDES[0],
                               display_name="引导帧",
                               tooltip=("引导帧会把参考视频的某一帧原样钉进生成结果。只在「只重绘风格与光线」模式下"
                                        "有正面意义；所有替换类模式（换人+换场景 / 只换人物 / 只换场景）下它钉的是"
                                        "原画面——原人物或原环境——会直接锁死替换，插件会自动跳过并提示。")),
                io.Combo.Input("audio_mode", options=AUDIO_MODES, default=AUDIO_MODES[0],
                               display_name="音频处理",
                               tooltip=("保留源音轨：原视频的声音原声直通输出（音画严格对齐），同时作为 <Audio 1> 条件引导口型与台词时序；"
                                        "重新生成音频：不喂原声，让模型按新画面自己配音（时长可能与画面不齐）；静音：解码后丢弃音轨。")),
                io.Combo.Input("ref_image_size", options=["match", "max"], default="match",
                               display_name="参考图尺寸",
                               tooltip="match 把参考图缩到与生成画布相当的像素量（快）；max 用 2048 短边，身份还原更好但明显更慢。"),
                io.Boolean.Input("downscale_source", default=True, display_name="参考视频缩放到画布", advanced=True,
                                 tooltip="把参考视频帧等比缩到生成画布附近再编码（强烈建议开启，1080p 源会非常慢）。"),
                io.Combo.Input("upscale_method", options=["lanczos", "bislerp", "nearest-exact"], default="lanczos",
                               display_name="缩放算法", advanced=True),
                io.Int.Input("steps", default=8, min=1, max=200, display_name="采样步数",
                             tooltip="官方叙事式 + euler：8 步即可（同种子实测比 16 步 er_sde 更快且场景更忠实，"
                                     "124 帧 84 秒 vs 169 秒）。六段式模板需 16 步起（8 步时开头第一秒保留原人物）；"
                                     "平铺模板 8 步即可。"),
                io.Combo.Input("sampler_name", options=SAMPLERS,
                               default="euler",
                               display_name="采样器",
                               tooltip="默认 euler：配合官方叙事式 8 步实测最快且质量最好（Viggle Remake 官方同为 euler 6 步）。"
                                       "六段式/平铺模板可继续用 er_sde。"),
                io.Combo.Input("scheduler", options=SCHEDULERS,
                               default="beta" if "beta" in SCHEDULERS else "normal",
                               display_name="调度器",
                               tooltip="beta 对 H3 的少步数采样更友好；官方示例也用 native_flow/beta 一类。"),
                io.Float.Input("denoise", default=1.0, min=0.0, max=1.0, step=0.05, display_name="去噪强度", advanced=True,
                               tooltip="1.0 = 从纯噪声重绘（替换最彻底）。0.6~0.8 会保留更多原片结构与画质。"),
                io.Int.Input("seed", default=2608102201, min=0, max=0xffffffffffffffff,
                             control_after_generate=True, display_name="随机种子",
                             tooltip="换人效果不理想时先换种子，再动 LoRA 强度。"),
            ],
            outputs=[H3_ONEWIRE.Output(display_name="任务数据包")],
        )

    @classmethod
    def execute(cls, bundle, **p) -> io.NodeOutput:
        if not isinstance(bundle, dict) or "length" not in bundle:
            raise RuntimeError("上游节点②没有把素材与画面尺寸传进来。")

        timer = StageTimer(total=3.0, label="③ 参考绑定")
        report_progress(0, 3)

        clip = bundle["clip"]
        vae = bundle["vae"]
        audio_vae = bundle.get("audio_vae")
        width = int(bundle["width"])
        height = int(bundle["height"])
        length = int(bundle["length"])
        audio_mode = p["audio_mode"]

        frames = bundle.get("frames")
        char_images = list(bundle.get("char_images") or [])
        scene_images = list(bundle.get("scene_images") or [])
        audio = bundle.get("audio")

        # ---- 模式 × LoRA 冲突检测 + 路线导航（多轮同种子实测结论，勿删）----
        _mode_str = str(p.get("mode") or "")
        try:
            _applied = list((bundle.get("log_model") or [None, []])[1] or [])
        except Exception:
            _applied = []
        _swap_lora_on = any("character_swap" in str(x).lower() for x in _applied)
        if _mode_str == "只换场景(保留原人物)":
            if _swap_lora_on:
                print("[AICG3D-CSR] ⚠ 冲突：当前是「只换场景(保留原人物)」，但节点①仍挂载 character_swap "
                      "人物替换 LoRA（%s）。该 LoRA 的训练目标就是替换人物，只要挂着就会重绘人物，"
                      "与模式下拉框无关——这就是只换场景时人物也被换掉的原因。请关闭该 LoRA，"
                      "或改用推荐链路。" % "、".join(str(x) for x in _applied if "character_swap" in str(x).lower()))
            print("[AICG3D-CSR] 路线建议（只换场景）：H3 单次生成无法稳定换景——源视频百余帧环境 token "
                  "压制单张场景图，画面内会时有时无（实测复现）。推荐：LoadVideo → 节点⑤场景合成器 + "
                  "场景图，人物保留原始像素、场景 100% 替换、无需采样。")
        elif _mode_str == "换人+换场景":
            if str(p.get("prompt_style") or "").startswith("官方叙事式"):
                print("[AICG3D-CSR] 官方叙事式：人物图与场景图将同时注入参考（人物=角色图、环境=场景图），"
                      "按官方'描述成片'规范生成提示词。")
            else:
                print("[AICG3D-CSR] 路线建议（换人+换场景）：单次生成同时换人+换景时，人物替换 LoRA "
                      "会把环境拉回源视频、与场景图指令对打，场景在片内时有时无且人物风格漂移（实测复现）。"
                      "本节点已自动启用人物优先策略（见下），场景替换请接节点⑤。")

        # ---- 「换人+换场景」人物优先策略（多轮同种子实测结论，勿删）----
        # 场景图注入后，场景锁与 character_swap LoRA 的"保留源环境"训练目标对打：
        # 场景时有时无，且模型为执行场景指令会在人物上让步（风格漂移、人数错乱）。
        # 自动模板下：按「只换人物」渲染、场景图不注入参考——④输出质量=只换人物（最稳），
        # 换景由节点⑤完成。自定义提示词模式不干预（用户自己负责）。
        # 例外：官方叙事式模板（描述成片）实测场景全程稳定，不再降级，人物+场景同时注入。
        _narrative = str(p.get("prompt_style") or "").startswith("官方叙事式")
        if _mode_str == "换人+换场景" and p["prompt_mode"] != PROMPT_MODES[1] and not _narrative:
            if scene_images:
                print("[AICG3D-CSR] 人物优先策略：已按「只换人物」生成提示词，%d 张场景图未注入参考。"
                      "④ 成片接「节点⑤场景合成器 + 场景图」即可完成换景（场景 100%% 替换）。"
                      % len(scene_images))
            scene_images = []
            p = dict(p)
            p["mode"] = "只换人物(保留原场景)"

        # ---- 分段计划：节点②的替换分段（无则整段一段）----
        seg_plan = list(bundle.get("segments") or [])
        seg_audios = list(bundle.get("seg_audios") or [])
        if not seg_plan:
            seg_plan = [(0, int(bundle.get("length") or (0 if frames is None else int(frames.shape[0]))), 0)]
            seg_audios = [audio] * len(seg_plan)
        n_seg = len(seg_plan)

        # ---- 参考视频按节点③的设置做最终画布缩放（逐段缩放，降低内存峰值）----
        method = p.get("upscale_method", "lanczos")
        tw, th = width, height
        if frames is not None and p.get("downscale_source", True):
            sw, sh = int(frames.shape[2]), int(frames.shape[1])
            tw, th = fit_size(sw, sh, width, height, max_up=1.0)
        elif frames is not None:
            tw, th = snap_multiple(int(frames.shape[2])), snap_multiple(int(frames.shape[1]))
        timer.step(1, "参考素材缩放参数就绪")

        # ---- 参考绑定（每段一次）：先图片（角色/物品 -> 场景），再该段的参考视频 ----
        ref_images = {}
        char_pics, scene_pics = [], []
        idx = 0
        for img in char_images:
            idx += 1
            ref_images["ref_image_%d" % idx] = img
            char_pics.append(idx)
        for img in scene_images:
            idx += 1
            ref_images["ref_image_%d" % idx] = img
            scene_pics.append(idx)

        prompt_extra = (p.get("prompt_extra") or "").strip()
        keep_audio = (p["audio_mode"] == AUDIO_MODES[0] and audio_vae is not None and audio is not None)
        prompt_style = str(p.get("prompt_style") or PROMPT_STYLES[0])
        if p["prompt_mode"] == PROMPT_MODES[1]:
            base_prompt = p["prompt"].strip()
        else:
            base_prompt = build_template(p["mode"], frames is not None, char_pics, scene_pics,
                                         "<Video 1>" if frames is not None else "",
                                         keep_audio=keep_audio, style=prompt_style)
        if prompt_extra:
            base_prompt = (base_prompt + " " + prompt_extra).strip()
        if not base_prompt:
            raise RuntimeError("提示词为空。")

        segments_data = []
        model_view_tiles = []      # 每段缩放补齐后的模型输入帧（预览用，只留 2 帧/段）
        for k, seg_item in enumerate(seg_plan):
            off, ln = int(seg_item[0]), int(seg_item[1])
            pre = int(seg_item[2]) if len(seg_item) > 2 else 0   # 上下文前缀帧数
            seg_audio = seg_audios[k] if k < len(seg_audios) else None
            seg_frames = None
            if frames is not None and ln > 0:
                # 参考窗口向前扩 pre 帧上下文（第 2 段起），再补齐到生成长度
                ext_start = max(0, off - pre)
                real = frames[ext_start:off + ln].contiguous()
                seg_frames = resize_frames(real, tw, th, method)
                model_frames = snap_up_frames(pre + ln)
                if int(seg_frames.shape[0]) < model_frames:
                    pad = seg_frames[-1:].repeat(model_frames - int(seg_frames.shape[0]), 1, 1, 1)
                    seg_frames = torch.cat([seg_frames, pad], dim=0)
                # 模型输入预览：缩放+补齐后真正喂给 ReferenceToVideo 的画面
                model_view_tiles.append(("第 %d 段 · 源视频输入首帧 %dx%d" % (k + 1, tw, th), seg_frames[0]))
                model_view_tiles.append(("第 %d 段 · 源视频输入中帧" % (k + 1),
                                         seg_frames[min(int(model_frames // 2), int(seg_frames.shape[0]) - 1)]))
            else:
                model_frames = ln

            ref_videos = {}
            ref_video_audios = {}
            if seg_frames is not None:
                ref_videos["ref_video_1"] = seg_frames
                # 官方节点按序号配对：ref_video_1 的原声必须写成 ref_video_audio_1
                if seg_audio is not None and audio_mode == AUDIO_MODES[0] and audio_vae is not None:
                    ref_video_audios["ref_video_audio_1"] = seg_audio

            if not ref_images and not ref_videos:
                raise RuntimeError("没有任何参考素材：既没有参考视频也没有参考图。")

            seg_prompt = base_prompt
            if p["prompt_mode"] != PROMPT_MODES[1] and k > 0 and pre > 0 and seg_frames is not None:
                # 段间衔接指令：本段开头会被上一段尾帧的引导片段钉住（节点④注入）
                # 六段式下衔接句必须落在 detailed_description 段内，不能拼在整段尾部
                tail = ("This segment continues directly from the end of the previous segment: its first %d frames "
                        "are guide frames showing the approved environment, lighting, colour and character "
                        "positions already established there. Start exactly from these guide frames, continue the "
                        "action seamlessly, and keep the same environment, lighting, colour and character "
                        "positions for the whole segment." % pre)
                marker = "overall_soundscape:"
                if marker in seg_prompt:
                    seg_prompt = seg_prompt.replace(marker, tail + "\n" + marker, 1)
                else:
                    seg_prompt = seg_prompt + " " + tail

            out = MiniMaxH3ReferenceToVideo.execute(
                clip=clip,
                prompt=seg_prompt,
                width=width,
                height=height,
                length=model_frames,
                ref_image_size=p["ref_image_size"],
                vae=vae,
                audio_vae=audio_vae,
                ref_images=ref_images or None,
                ref_videos=ref_videos or None,
                ref_video_audios=ref_video_audios or None,
            )
            segments_data.append({
                "positive": out.result[0],
                "latent": out.result[1],
                "length": int(ln),
                "off": off,
                "prefix": int(pre),
                "model_frames": int(model_frames),
                "has_video": seg_frames is not None,
            })
            timer.step(1.0 + 1.0 * (k + 1) / n_seg, "参考编码 第 %d/%d 段完成" % (k + 1, n_seg))

        total_frames = sum(s["length"] for s in segments_data)
        audio_used = sum(1 for k, item in enumerate(seg_plan)
                         if (seg_audios[k] if k < len(seg_audios) else None) is not None)
        ref_video_count = 1 if (frames is not None and total_frames > 0) else 0

        guide_mode = p.get("guide_frame", GUIDES[0])
        guide_used = ""
        # 所有替换类模式下，引导帧钉的都是源视频原画面（原人物/原环境），
        # 与替换指令直接冲突：首帧钉死原画面、尾帧钉死原环境——一律自动跳过并提示。
        if guide_mode != GUIDES[0] and str(p.get("mode") or "") in (
                "换人+换场景", "只换人物(保留原场景)", "只换场景(保留原人物)"):
            print("[AICG3D-CSR] 已自动跳过「引导帧」（%s）：%s 模式下引导帧钉的是源视频原画面"
                  "（原人物/原环境），会把替换锁死——实测同种子复现。要锁定构图请用只重绘模式，"
                  "分段连续性由节点④的衔接机制负责。"
                  % (guide_mode, p.get("mode")))
            guide_mode = GUIDES[0]
        if guide_mode != GUIDES[0]:
            if n_seg > 1:
                print("[AICG3D-CSR] 分段替换模式下引导帧已自动跳过（引导帧钉的是原画面，会造成段间不连续）。")
            elif not segments_data[0]["has_video"]:
                raise RuntimeError("引导帧需要参考视频。")
            else:
                off, ln = int(seg_plan[0][0]), int(seg_plan[0][1])
                gimg = frames[off] if guide_mode == GUIDES[1] else frames[off + ln - 1]
                gimg = resize_frames(gimg.unsqueeze(0) if gimg.ndim == 3 else gimg, width, height, "lanczos")
                segments_data[0]["positive"] = MiniMaxH3AddGuide.execute(
                    segments_data[0]["positive"], segments_data[0]["latent"],
                    0 if guide_mode == GUIDES[1] else max(0, ln - 1),
                    vae=vae, audio_vae=audio_vae, image=gimg,
                ).result[0]
                guide_used = guide_mode
        timer.done("条件与音视频 latent 已生成（共 %d 段）" % n_seg)

        bundle = dict(bundle)
        bundle.update({
            "frames": frames,
            "segments_data": segments_data,
            "positive": segments_data[0]["positive"],
            "latent": segments_data[0]["latent"],
            "final_prompt": base_prompt,
            "prompt_style": prompt_style,
            "ref_counts": [len(ref_images), ref_video_count, audio_used],
            "guide_used": guide_used,
            "seg_count": n_seg,
            "keep_audio": audio_mode != AUDIO_MODES[2],
            "regen_audio": audio_mode == AUDIO_MODES[1],
            "steps": int(p["steps"]),
            "sampler_name": str(p["sampler_name"]),
            "scheduler": str(p["scheduler"]),
            "denoise": float(p["denoise"]),
            "seed": int(p["seed"]),
        })

        print("[AICG3D-CSR] 参考：图片 %d 张 / 分段 %d 段 / 带原声段 %d ｜ 引导：%s" % (
            len(ref_images), n_seg, audio_used, guide_used or "无"))
        print("[AICG3D-CSR] 最终提示词：" + base_prompt)
        if bundle.get("notice"):
            print("[AICG3D-CSR] 提示：" + human_note([bundle["notice"]]))

        # ---- 底部预览：核对绑定关系（哪张图对应 <Picture i>）----
        preview = None
        try:
            tiles = []
            has_video = frames is not None and bool(segments_data) and segments_data[0]["has_video"]
            if has_video and int(frames.shape[0]) > 0:
                tiles.append(("参考视频 · 首帧", frames[seg_plan[0][0]]))
                if n_seg > 1:
                    tiles.append(("第 2 段起始（衔接处）", frames[seg_plan[1][0]]))
                tiles.append(("参考视频 · 尾帧", frames[seg_plan[-1][0] + seg_plan[-1][1] - 1]))
            for i, t in enumerate(char_images):
                tiles.append(("角色/物品 %d（=%s）" % (i + 1, _pic(i + 1)), t.reshape(t.shape[-3], t.shape[-2], 3)))
            base = len(char_images)
            for i, t in enumerate(scene_images):
                tiles.append(("场景 %d（=%s）" % (i + 1, _pic(base + i + 1)), t.reshape(t.shape[-3], t.shape[-2], 3)))
            for lbl, fr in model_view_tiles:
                tiles.append((lbl, fr))
            head = [
                "替换模式：%s ｜ %dx%d ｜ %d 帧 / %d 段 ｜ 步数 %d ｜ %s / %s ｜ 种子 %d" % (
                    p["mode"], width, height, total_frames, n_seg, bundle["steps"], bundle["sampler_name"],
                    bundle["scheduler"], bundle["seed"]),
                "参考图 %d 张 ｜ 带原声段 %d/%d ｜ 参考图尺寸：%s ｜ 引导帧：%s" % (
                    len(ref_images), audio_used, n_seg,
                    p["ref_image_size"], guide_used or "不用"),
            ]
            note = ("上排=原始素材与 <Picture i> 的绑定关系；带「源视频输入」的格子是缩放补齐后模型真正看到的"
                    "源视频画面——这里显示原人物是正常的：替换发生在模型输出端（看节点④的成片），"
                    "节点③预览永远不显示替换结果。重点检查拉伸变形、黑边和补齐冻结帧。")
            preview = build_montage(tiles, cols=4, cell=208, header_lines=head, note=note)
        except Exception as exc:
            print("[AICG3D-CSR] 预览图生成失败（不影响生成）：%s" % exc)

        if preview is not None:
            return io.NodeOutput(bundle, ui=ui.PreviewImage(preview.unsqueeze(0), cls=cls))
        return io.NodeOutput(bundle)

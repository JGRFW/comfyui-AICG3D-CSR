# -*- coding: utf-8 -*-
"""AICG3D-CSR 提示词模板（本插件原创文本，未引用任何外部规范原文）。

写法约定（都是自己多轮实测总结出来的，不是任何第三方文档的格式）：

    1. 只描述「做完之后的片子长什么样」，不写命令句。H3 的 BasicGuider 没有
       负向条件，命令式措辞（Replace / Delete / Must）反而会和参考视频打架。
    2. 段落用固定六块，块名是本插件自己的命名：
           reference_roles   每份素材在成片里扮演什么
           one_line          一句话概括成片
           kept_from_source  只列「必须原样保留」的东西
           shot_description  逐段描述画面本身
           sound             环境声与对白
           music             配乐
    3. kept_from_source 里只写要留下的内容。这一块会被字面执行，写进去的都会
       被留住，所以「不要什么」不写在这里。
    4. 换人换景时环境段放最前、人物段在后；实测环境描述先行，场景才钉得住。
    5. 三套模板各自只描述本模式要发生的那一种替换，不把无关替换写进正文。
"""

STYLE_PERSON = "AICG3D换人提示词格式"
STYLE_SCENE = "AICG3D换景提示词格式"
STYLE_BOTH = "AICG3D换人换景提示词格式"
PROMPT_STYLES = [STYLE_PERSON, STYLE_SCENE, STYLE_BOTH]

# 替换模式 → 对应格式（自动模板下强制对齐，避免选错格式导致要替换的东西没被写进提示词）
STYLE_FOR_MODE = {
    "只换人物(保留原场景)": STYLE_PERSON,
    "只换场景(保留原人物)": STYLE_SCENE,
    "换人+换场景": STYLE_BOTH,
    "只重绘风格与光线": STYLE_BOTH,   # 只重绘单独走风格模板，这里仅作占位
}

# 老工作流 JSON 里可能存着早期格式名，载入时按模式自动折算
LEGACY_STYLES = (
    "官方叙事式",
    "六段式(质量优先·建议16步)",
    "平铺(速度优先·8步稳)",
)


def _pic(i):
    return "<Picture %d>" % i


def style_for_mode(mode):
    """按替换模式给出应当使用的格式。"""
    return STYLE_FOR_MODE.get(str(mode or ""), STYLE_BOTH)


def normalize_style(style, mode):
    """把旧格式名/空值统一折算成三套格式之一。"""
    s = str(style or "").strip()
    if s in PROMPT_STYLES:
        return s
    return style_for_mode(mode)


def _sections(roles, one_line, kept, shot, sound, music):
    return "\n".join([
        "reference_roles:",
        "\n".join(roles),
        "",
        "one_line:",
        one_line,
        "",
        "kept_from_source:",
        "\n".join(kept),
        "",
        "shot_description:",
        "\n".join(shot),
        "",
        "sound:",
        sound,
        "",
        "music:",
        music,
    ])


def _audio_lines(keep_audio):
    if keep_audio:
        return ("The dialogue, room tone and effects of the source clip are heard as they are, "
                "lined up with the picture.",
                "No music is added; the finished video carries only what the source already has.")
    return ("The finished video has no sound.", "No music.")


def _text_to_video(mode, chars, scenes):
    """没有参考视频时退化为纯图生视频描述。"""
    lines = []
    if chars:
        lines.append("The performer is the person of %s; face, hair, build and clothing follow that picture "
                     "in every frame." % chars)
    if scenes:
        lines.append("The whole action happens inside the place shown by %s; its walls, furniture, "
                     "materials and light stay the same for the entire shot." % scenes)
    lines.append("Movement is steady and the appearance does not change from the first frame to the last.")
    return _sections(
        roles=lines or ["One steady shot of a single person in a room."],
        one_line=" ".join(lines),
        kept=["Steady appearance, steady light, natural movement."],
        shot=[" ".join(lines)],
        sound="Room tone that matches the action.",
        music="No music.",
    )


# ---------------------------------------------------------------------------
# 换人：人物换掉，原场景 / 原光线 / 原构图全部保留
# ---------------------------------------------------------------------------
def _build_person_swap(has_video, char_pics, scene_pics, video_tag, keep_audio):
    n = len(char_pics)
    cast = " + ".join(_pic(i) for i in char_pics)

    roles = ["<Video 1> is the footage being restaged: it carries the movement, the timing, the gestures, "
             "the facial acting, the camera path, the framing and the edit points, and it also carries the "
             "place itself - the room, its light and its objects stay as they are in that footage."]
    for i in range(n):
        roles.append("%s carries only the appearance of on-screen person %d: face, hair, skin tone, build "
                     "and clothing." % (_pic(char_pics[i]), i + 1))
    if keep_audio:
        roles.append("The audio of <Video 1> is kept as it is and plays with the finished picture.")

    one_line = ("The performance of <Video 1> is carried by new faces: the people on screen are the ones in "
                "%s, moving exactly as before inside the same room, under the same light, in the same "
                "framing. The change of face is finished on the first frame and holds to the last." % cast)

    kept = ["From <Video 1>: the room, its walls and floor, the furniture, the objects, the light, the colour "
            "of the scene, the composition, and every part of the movement - timing, gestures, camera path, "
            "framing and edit points."]
    for i in range(n):
        kept.append("From %s: face, hair, skin tone, build and clothing of character %d, unchanged in every "
                    "frame." % (_pic(char_pics[i]), i + 1))
    if keep_audio:
        kept.append("From the source audio: the whole track, in sync with the picture.")

    shot = []
    if n >= 2:
        order = ", ".join("person %d follows %s" % (i + 1, _pic(char_pics[i])) for i in range(n))
        shot.append("The screen holds new performers, mapped in the order they appear - %s. One performer in "
                    "the source is one character here; two performers are the same two characters, in the "
                    "same places on screen." % order)
    else:
        shot.append("Every performer on screen is the character of %s. A single performer is that one "
                    "character; if another person walks into the frame, that person carries the same "
                    "appearance." % cast)
    shot.append("Face, hair, skin tone, build and clothing follow the reference pictures exactly, frame after "
                "frame. What belonged to the source performers - their faces, their hair, their clothes - is "
                "gone. The head count never changes: nobody disappears, nobody is added, and two people never "
                "fade into one face.")
    shot.append("The place stays the place of <Video 1>: the same room, the same walls and furniture, the same "
                "objects, the same light, unchanged through the whole shot. The new performers stand inside "
                "that room, take its light on their skin and clothes, and throw shadows that belong to it, so "
                "they read as being in the room rather than laid over it.")
    shot.append("The body movement, the poses, the gestures, the rhythm, the camera path and the framing are "
                "the ones of <Video 1> from beginning to end.")
    shot.append("Nothing drifts: the same faces, the same clothes, the same room and the same light from the "
                "first frame to the last, with no flicker and no jump back to the old appearance.")
    if scene_pics:
        shot.append("%s is not part of this result; the place here is the one already in <Video 1>."
                    % " + ".join(_pic(i) for i in scene_pics))

    sound, music = _audio_lines(keep_audio)
    return _sections(roles, one_line, kept, shot, sound, music)


# ---------------------------------------------------------------------------
# 换景：环境换掉，人物身份原样保留
# ---------------------------------------------------------------------------
def _build_scene_swap(has_video, char_pics, scene_pics, video_tag, keep_audio):
    scenes = " + ".join(_pic(i) for i in scene_pics) if scene_pics else ""
    first_scene = _pic(scene_pics[0]) if scene_pics else ""

    roles = ["<Video 1> is the footage being restaged: it carries the performers and who they are, the "
             "movement, the timing, the gestures, the camera path, the framing and the edit points. The place "
             "it was shot in is not part of this result."]
    if scenes:
        roles.append("%s is the place of the finished video, seen as a whole: walls, floor, ceiling, windows, "
                     "furniture, decoration, materials, objects and the light in that place. It is a place "
                     "reference only, never a person." % scenes)
    if keep_audio:
        roles.append("The audio of <Video 1> is kept as it is and plays with the finished picture.")

    one_line = ("The performers of <Video 1> keep their faces and their actions, and the action now happens "
                "inside the place of %s. The place is already the new one on the first frame and stays the "
                "same to the last." % (first_scene or scenes or "the reference"))

    kept = ["From <Video 1>: the performers themselves - faces, hair, clothing, build, expressions - plus the "
            "movement, the timing, the gestures, the camera path, the framing and the edit points."]
    if scenes:
        kept.append("From %s: the place as a whole - layout, walls, floor, ceiling, furniture, decoration, "
                    "materials, objects and light - in every frame." % scenes)
    if keep_audio:
        kept.append("From the source audio: the whole track, in sync with the picture.")

    shot = []
    if scenes:
        shot.append("Every frame is shot inside %s: the same walls, the same floor and ceiling, the same "
                    "furniture and decoration, the same materials and objects, lit from the same side. What "
                    "makes that place recognisable is in view for the whole shot." % scenes)
        shot.append("The room of the source is not here at all, in any part of any frame: its layout is "
                    "replaced, its furniture is replaced, its materials and its light are replaced, and the "
                    "new room is never blended with the old one.")
    shot.append("The performers on screen are the same people as in <Video 1>, with the same faces, hair, "
              "build, clothing and expressions in every frame. The place reference never touches who they are.")
    if not char_pics:
        shot.append("No person taken from any reference picture appears in this video.")
    shot.append("The performers stand in the new place, take its light on skin and clothing, and throw "
                "shadows that belong to that place, so they read as standing inside it rather than placed on "
                "top of it.")
    shot.append("The movement, the poses, the gestures, the rhythm, the camera path and the framing are those "
                "of <Video 1>, with the camera travelling through the new place at the same angles.")
    shot.append("Nothing drifts: the same place, the same faces, the same light from the first frame to the "
                "last, with no flicker and no slide back towards the old room.")
    if char_pics:
        shot.append("%s serves only as a reminder of who the performers are, never as a source of a new "
                    "appearance." % " + ".join(_pic(i) for i in char_pics))

    sound, music = _audio_lines(keep_audio)
    return _sections(roles, one_line, kept, shot, sound, music)


# ---------------------------------------------------------------------------
# 换人换景：人物与环境同时替换（环境段先行）
# ---------------------------------------------------------------------------
def _build_both_swap(has_video, char_pics, scene_pics, video_tag, keep_audio):
    n = len(char_pics)
    cast = " + ".join(_pic(i) for i in char_pics)
    scenes = " + ".join(_pic(i) for i in scene_pics) if scene_pics else ""

    roles = ["<Video 1> carries movement only: the timing, the gestures, the facial acting, the camera path, "
             "the framing and the edit points. It carries no identity and no place."]
    for i in range(n):
        roles.append("%s carries the appearance of on-screen person %d: face, hair, skin tone, build and "
                     "clothing." % (_pic(char_pics[i]), i + 1))
    if scenes:
        roles.append("%s is the place of the finished video, taken as a whole: walls, floor, ceiling, windows, "
                     "furniture, decoration, materials, objects and light. It is a place reference only, never "
                     "a person." % scenes)
    if keep_audio:
        roles.append("The audio of <Video 1> is kept as it is and plays with the finished picture.")

    if scenes:
        one_line = ("The action of <Video 1> is performed inside the place of %s by the characters of %s. Both "
                    "changes are finished on the first frame and hold to the last, with nothing sliding back."
                    % (_pic(scene_pics[0]), cast or "the reference pictures"))
    else:
        one_line = ("The performers of <Video 1> are replaced by the characters of %s, doing the same things "
                    "in the same room as before." % cast)

    kept = ["From <Video 1>: movement only - timing, gestures, camera path, framing and edit points. Both the "
            "identities and the place are new."]
    for i in range(n):
        kept.append("From %s: face, hair, skin tone, build and clothing of character %d, in every frame."
                    % (_pic(char_pics[i]), i + 1))
    if scenes:
        kept.append("From %s: the place as a whole - layout, walls, floor, ceiling, furniture, decoration, "
                    "materials, objects and light - in every frame." % scenes)
    if keep_audio:
        kept.append("From the source audio: the whole track, in sync with the picture.")

    shot = []
    # 环境段先行：实测环境描述在前，场景才钉得住
    if scenes:
        shot.append("Every frame is shot inside %s: the same walls, floor and ceiling, the same furniture and "
                    "decoration, the same materials and objects, lit from the same side, with what makes that "
                    "place recognisable in view the whole time." % scenes)
        shot.append("The room of the source is not here in any part of any frame: its layout, furniture, "
                    "materials and light are all replaced, and the new room is never mixed with the old one.")
    if n >= 2:
        order = ", ".join("person %d follows %s" % (i + 1, _pic(char_pics[i])) for i in range(n))
        lead = ("Inside this place the screen holds new performers, mapped in the order they appear - %s. One "
                "performer in the source is one character here; two performers are the same two characters, "
                "in the same places on screen." % order)
    else:
        lead = ("Inside this place every performer on screen is the character of %s. A single performer is "
                "that character; if someone else walks in, that person carries the same appearance." % cast)
    shot.append(lead)
    shot.append("Face, hair, skin tone, build and clothing follow the reference pictures exactly, frame after "
                "frame. What belonged to the source performers is gone. The head count never changes: nobody "
                "disappears, nobody is added, and two people never fade into one face.")
    shot.append("The new performers take the light of the new place on skin and clothing and throw shadows "
                "that belong to it, so they sit inside the room instead of being laid over it.")
    shot.append("The movement, the poses, the gestures, the rhythm, the camera path and the framing are those "
                "of <Video 1>, with the camera travelling through the new place at the same angles.")
    shot.append("Nothing drifts: the same faces, the same room, the same light from the first frame to the "
                "last, with no flicker and no change of face or place in between.")

    sound, music = _audio_lines(keep_audio)
    return _sections(roles, one_line, kept, shot, sound, music)


# ---------------------------------------------------------------------------
# 只重绘风格与光线：不换人也不换景，只搬色调与质感
# ---------------------------------------------------------------------------
def _build_restyle(has_video, char_pics, scene_pics, video_tag, keep_audio):
    look = " + ".join(_pic(i) for i in (scene_pics or char_pics))
    roles = ["<Video 1> is the footage being restaged: it carries the performers and who they are, the "
             "movement, the timing, the gestures, the composition, the framing and the camera path.",
             "%s is the look reference: it carries colour, texture, the quality of the light and the mood, "
             "and nothing else." % look]
    if keep_audio:
        roles.append("The audio of <Video 1> is kept as it is and plays with the finished picture.")

    one_line = ("The performers, the action, the composition and the camera path stay exactly as they are in "
                "<Video 1>, while colour, texture, light and mood become those of %s." % look)

    kept = ["From <Video 1>: the performers and who they are, the movement, the timing, the gestures, the "
            "composition, the framing and the camera path.",
            "From %s: colour, texture, the quality of light and mood only; its people and its layout are left "
            "behind." % look]
    if keep_audio:
        kept.append("From the source audio: the whole track, in sync with the picture.")

    shot = ["Colour, texture and the quality of light of %s sit over the whole frame, the same on the first "
            "frame and on the last." % look,
            "The performers, their faces, their clothes and expressions, the composition, the objects and the "
            "camera path stay as they are in <Video 1>; no identity, no layout and no object changes.",
            "The look holds steady through the shot, with no flicker and no shift between frames."]

    sound, music = _audio_lines(keep_audio)
    return _sections(roles, one_line, kept, shot, sound, music)


def build_template(mode, has_video, char_pics, scene_pics, video_tag,
                   keep_audio=True, continuation=0, style=None):
    """按「提示词格式」生成英文成片描述。三套格式各自绑定一种替换模式。"""
    normalize_style(style, mode)  # 保持入参校验；实际分支由 mode 决定
    chars = " + ".join(_pic(i) for i in char_pics) if char_pics else ""
    scenes = " + ".join(_pic(i) for i in scene_pics) if scene_pics else ""

    if not char_pics and not scene_pics:
        return ""

    if not has_video:
        return _text_to_video(mode, chars, scenes)

    m = str(mode or "")
    if m == "只换场景(保留原人物)" and scene_pics:
        return _build_scene_swap(True, char_pics, scene_pics, video_tag, keep_audio)
    if m == "只换人物(保留原场景)":
        return _build_person_swap(True, char_pics, scene_pics, video_tag, keep_audio)
    if m == "换人+换场景":
        return _build_both_swap(True, char_pics, scene_pics, video_tag, keep_audio)
    if scene_pics or char_pics:
        return _build_restyle(True, char_pics, scene_pics, video_tag, keep_audio)
    return ""

"""Clip editor data and portrait rendering shared by the save and export routes."""
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Region(BaseModel):
    x: float = Field(ge=0, lt=1)
    y: float = Field(ge=0, lt=1)
    width: float = Field(gt=.001, le=1)
    height: float = Field(gt=.001, le=1)

    @model_validator(mode='after')
    def valid(self):
        if self.x + self.width > 1.000001 or self.y + self.height > 1.000001:
            raise ValueError('Region must be inside the video')
        return self


class Bounds(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)


class Caption(Bounds):
    text: str = Field(max_length=2000)


class PostText(BaseModel):
    description: str = Field(default='', max_length=2200)
    hashtags: str = Field(default='', max_length=500)


class EditorSettings(BaseModel):
    layout: Literal['full', 'split'] = 'full'
    facecam: Region | None = None
    main: Region | None = None
    subtitles: bool = True
    subtitle_style: Literal['clean', 'bold'] = 'clean'
    note: str = Field(default='', max_length=500)
    post: PostText | None = None


class EditorEdits(Bounds):
    editor: EditorSettings
    source_captions: list[Caption] | None = Field(default=None, max_length=5000)


def source_captions(clip):
    if 'source_captions' in clip:
        return clip['source_captions']
    offset = clip['start']
    return [dict(c, start=c['start'] + offset, end=c['end'] + offset) for c in clip['captions']]


def clip_captions(track, start, end):
    return [
        dict(c, start=max(c['start'], start) - start, end=min(c['end'], end) - start)
        for c in track if c['end'] > start and c['start'] < end
    ]


def portrait_graph(editor, output_width=1080, output_height=1920):
    def fit(height):
        return (f"scale='max(2,trunc(min({output_width},{height}*dar)/2)*2)':"
                f"'max(2,trunc(min({height},{output_width}/dar)/2)*2)',setsar=1,"
                f'pad={output_width}:{height}:(ow-iw)/2:(oh-ih)/2:black')

    if editor['layout'] == 'full':
        return f'[0:v:0]{fit(output_height)}[vout]'

    filters = ['[0:v:0]split=2[face][main]']
    for key, source in [('facecam', 'face'), ('main', 'main')]:
        r = editor[key]
        # Round to pixel boundaries. Exact cropping also allows odd coordinates
        # in subsampled sources and keeps the selection aligned with the preview.
        x, y = r['x'], r['y']
        width, height = min(1, x + r['width']), min(1, y + r['height'])
        filters.append(
            f"[{source}]crop='max(1,round(iw*{width})-round(iw*{x}))':"
            f"'max(1,round(ih*{height})-round(ih*{y}))':"
            f"'min(iw-1,round(iw*{x}))':'min(ih-1,round(ih*{y}))':exact=1,"
            f'{fit(output_height // 2)}[{source}_fit]'
        )
    filters.append('[face_fit][main_fit]vstack=inputs=2[vout]')
    return ';'.join(filters)



def portrait_subtitles(captions, preset):
    """Build ASS at the same reference resolution and margins as the preview."""
    bold = preset == 'bold'
    color = '002CE0FF' if bold else '00FFFFFF'
    size, outline = (48, 4.5) if bold else (41, 2.8)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,Arial,{size},&H{color},&H{color},&H00000000,&H00000000,{-1 if bold else 0},0,0,0,100,100,0,0,1,{outline},0,2,56,56,190,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def stamp(seconds):
        minutes, centiseconds = divmod(round(seconds * 100), 6000)
        hours, minutes = divmod(minutes, 60)
        return f'{hours}:{minutes:02}:{centiseconds // 100:02}.{centiseconds % 100:02}'

    lines = []
    for cue in captions:
        text = cue['text'].strip()
        if not text:
            continue
        # Keep typed characters literal, including ASS tags and line break syntax.
        text = (text.replace('\\', '\\' + '\u200b').replace('{', r'\{').replace('}', r'\}')
                .replace('\r\n', '\n').replace('\r', '\n').replace('\n', r'\N'))
        lines.append(f'Dialogue: 0,{stamp(cue["start"])},{stamp(cue["end"])},Caption,,0,0,0,,{text}')
    return header + '\n'.join(lines) + '\n' if lines else ''

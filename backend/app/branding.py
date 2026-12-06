"""Workspace-wide ClipFrenzy profile and the shared portrait header renderer."""
from datetime import date, timedelta
from functools import lru_cache
import hashlib
from io import BytesIO
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from PIL import Image, ImageDraw, ImageFont, ImageOps
from .context import TWEET_EMOJI

WIDTH = 1080
HEIGHT = 1920
FOOTAGE_TOP = 720
FOOTAGE_HEIGHT = 900
DARK = '#0b0b10'
AVATAR_SIZE = 116
PROFILE_BOX = (400, 116)
HOOK_BOX = (936, 280)
PROFILE_ORIGIN = {'x': 72, 'y': 252}
HOOK_ORIGIN = {'x': 72, 'y': 410}
TWEET_PADDING = 28
TWEET_BODY_HEIGHT = 108
TWEET_QUOTE_TOP = 122
TWEET_QUOTE_HEIGHT = 64
TWEET_FOOTER_GAP = 14
TWEET_METADATA_HEIGHT = 40
ENGAGEMENT_SIZE = (936, 88)
FOLLOW_SIZE = (144, 56)
PROFILE_FOOTER_MAX_Y = FOOTAGE_TOP - PROFILE_BOX[1] - ENGAGEMENT_SIZE[1] - 2 * TWEET_FOOTER_GAP
HOOK_FOOTER_MAX_Y = FOOTAGE_TOP - TWEET_QUOTE_TOP - TWEET_QUOTE_HEIGHT - ENGAGEMENT_SIZE[1] - 2 * TWEET_FOOTER_GAP
TWEET_FILL = "#131212"
TWEET_BORDER = '#414141'
BRAND_RENDER_VERSION = 8
MAX_AVATAR_BYTES = 8 * 1024 * 1024


def subtitle_center(video):
    aspect = video.get('display_aspect_ratio') or video['width'] / video['height']
    # Match the even-pixel, top-aligned footage in the portrait filter.
    footage_height = max(2, int(min(FOOTAGE_HEIGHT, WIDTH / aspect) / 2) * 2)
    return (FOOTAGE_TOP + footage_height + HEIGHT) // 2


def avatar_path(root, ident):
    return root / 'branding' / f'{ident}.png'


def avatar_id(root):
    try:
        return (root / 'branding' / 'current').read_text().strip() or None
    except FileNotFoundError:
        return None


def atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        candidate = Path(file.name)
        try:
            file.write(data)
            file.close()
            candidate.replace(path)
        finally:
            candidate.unlink(missing_ok=True)


def save_avatar(root, data):
    with Image.open(BytesIO(data), formats=['JPEG', 'PNG', 'WEBP']) as image:
        if image.width * image.height > 24_000_000:
            raise ValueError('Choose an image smaller than 24 megapixels.')
        avatar = ImageOps.fit(ImageOps.exif_transpose(image).convert('RGBA'), (348, 348))
    mask = Image.new('L', avatar.size)
    ImageDraw.Draw(mask).ellipse((0, 0, 347, 347), fill=255)
    avatar.putalpha(mask)
    output = BytesIO()
    avatar.save(output, format='PNG')
    image_bytes = output.getvalue()
    ident = hashlib.sha256(image_bytes).hexdigest()
    target = avatar_path(root, ident)
    target.parent.mkdir(exist_ok=True)
    if not target.exists():
        atomic_write(target, image_bytes)
    atomic_write(target.parent / 'current', ident.encode())
    return ident


def font(size, bold=False):
    mac = 'Arial Bold.ttf' if bold else 'Arial.ttf'
    linux = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
    for path in (f'/System/Library/Fonts/Supplemental/{mac}', f'/usr/share/fonts/truetype/dejavu/{linux}'):
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size=size)


def wrapped(text, measure, width):
    lines, line = [], ''
    for word in text.split():
        candidate = f'{line} {word}' if line else word
        if measure(candidate) <= width:
            line = candidate
            continue
        if line:
            lines.append(line)
        line = ''
        for char in word:
            if line and measure(line + char) > width:
                lines.append(line)
                line = ''
            line += char
    if line:
        lines.append(line)
    return '\n'.join(lines)


def fit_text(draw, text, y, height, size, color, bold=False):
    if not text.strip():
        return
    for point in range(size, 9, -2):
        face = font(point, bold)
        lines = wrapped(text, lambda line: draw.textlength(line, font=face), 878)
        left, top, right, bottom = draw.multiline_textbbox((0, 0), lines, font=face, spacing=8)
        if right - left <= 898 and bottom - top <= height:
            draw.multiline_text((-left, y - top), lines, fill=color, font=face, spacing=8)
            return


EMOJI_RUNS = re.compile(f'({TWEET_EMOJI.pattern})')


@lru_cache(maxsize=128)
def emoji_glyph(char, size):
    # Color emoji fonts ship fixed bitmap sizes. Render at a native size and scale the tile.
    for path, strike in (('/System/Library/Fonts/Apple Color Emoji.ttc', 48),
                         ('/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf', 109)):
        try:
            face = ImageFont.truetype(path, strike)
            left, top, right, bottom = face.getbbox(char)
            tile = Image.new('RGBA', (right - left, bottom - top))
            ImageDraw.Draw(tile).text((-left, -top), char, font=face, embedded_color=True)
            if tile.getbbox():
                return ImageOps.contain(tile, (size, size), Image.Resampling.LANCZOS)
        except OSError:
            continue
    return None


def fit_emoji_hook(image, hook):
    if not TWEET_EMOJI.search(hook):
        return False
    draw = ImageDraw.Draw(image)
    for size in range(44, 9, -2):
        face = font(size)

        def measure(text):
            return sum(size if TWEET_EMOJI.fullmatch(part) else draw.textlength(part, font=face)
                       for part in EMOJI_RUNS.split(text))

        lines = wrapped(hook, measure, 878).splitlines()
        if len(lines) * (size + 8) - 8 > TWEET_BODY_HEIGHT:
            continue
        for index, line in enumerate(lines):
            left, top = 0, index * (size + 8)
            for part in EMOJI_RUNS.split(line):
                emoji = TWEET_EMOJI.fullmatch(part)
                tile = emoji_glyph(part, size) if emoji else None
                if tile:
                    image.alpha_composite(tile, (round(left), top + (size - tile.height) // 2))
                elif part:
                    draw.text((left, top + size // 2), part, font=face, fill='#ffffff', anchor='lm')
                left += size if emoji else draw.textlength(part, font=face)
        return True
    return False


def profile_image(root, ident):
    image = Image.new('RGBA', PROFILE_BOX)
    draw = ImageDraw.Draw(image)
    if ident and avatar_path(root, ident).is_file():
        with Image.open(avatar_path(root, ident)) as avatar:
            image.alpha_composite(avatar.resize((AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS))
    else:
        draw.ellipse((0, 0, 115, 115), fill='#262334')
        draw.text((58, 58), 'CF', font=font(32, True), fill='#f8f5ff', anchor='mm')
    draw.text((139, 12), 'ClipFrenzy', font=font(44, True), fill='#ffffff')
    draw.text((139, 70), '@clipfrenzy420', font=font(32), fill='#d9d5e4')
    return image


def hook_image(hook, quote):
    image = Image.new('RGBA', HOOK_BOX)
    draw = ImageDraw.Draw(image)
    if not fit_emoji_hook(image, hook):
        fit_text(draw, hook, 0, TWEET_BODY_HEIGHT, 44, '#ffffff')
    if quote:
        fit_text(draw, f'“{quote}”', TWEET_QUOTE_TOP, TWEET_QUOTE_HEIGHT, 34, '#e1dce9')
    return image


def decorative_counts(clip_id):
    values = hashlib.sha256(clip_id.encode()).digest()
    return {
        'comments': 1 + values[0] % 10,
        'retweets': 1 + values[1] % 10,
        'likes': 10 + int.from_bytes(values[2:4], 'big') % 91,
        'bookmarks': 1 + values[4] % 15,
    }


def decorative_metadata(clip_id, today=None):
    values = hashlib.sha256(clip_id.encode()).digest()
    hours = (0, 1, 2, *range(12, 24))
    hour = hours[values[5] % len(hours)]
    minute = values[6] % 60
    first = date(2026, 1, 1)
    days = max(0, ((today or date.today()) - first).days)
    post_date = first + timedelta(days=int.from_bytes(values[7:11], 'big') % (days + 1))
    return {
        'time': f'{hour % 12 or 12}:{minute:02d} {"AM" if hour < 12 else "PM"}',
        'date': post_date.isoformat(),
        'views': 1000 + int.from_bytes(values[11:15], 'big') % 4001,
    }



def follow_image():
    image = Image.new('RGBA', FOLLOW_SIZE)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, FOLLOW_SIZE[0] - 1, FOLLOW_SIZE[1] - 1), radius=28, fill='#bba4f0')
    draw.text((72, 28), 'Follow', font=font(29, True), fill=TWEET_FILL, anchor='mm')
    return image


def engagement_image(counts, metadata):
    image = Image.new('RGBA', ENGAGEMENT_SIZE)
    draw = ImageDraw.Draw(image)
    post_date = date.fromisoformat(metadata['date'])
    views = f"{metadata['views'] / 1000:.1f}".removesuffix('.0')
    label = f"{metadata['time']} · {post_date:%b} {post_date.day}, {post_date.year} · {views}K views"
    draw.text((4, 18), label, font=font(30), fill='#bbaacc', anchor='lm')
    draw.line((0, TWEET_METADATA_HEIGHT + 1, ENGAGEMENT_SIZE[0] - 1, TWEET_METADATA_HEIGHT + 1),
              fill=TWEET_BORDER, width=2)
    color = '#c9b8e1'
    icons = (
        (((3, 3), (10, 1), (23, 1), (29, 5), (29, 17), (23, 22),
          (13, 22), (6, 28), (6, 22), (2, 18), (2, 7), (3, 3)),),
        (((1, 8), (7, 2), (13, 8)), ((7, 3), (7, 21), (20, 21)),
         ((18, 20), (25, 26), (31, 20)), ((25, 25), (25, 7), (13, 7))),
        (((16, 8), (13, 3), (8, 1), (4, 2), (1, 6), (1, 12), (5, 18), (16, 28),
          (27, 18), (31, 12), (31, 6), (28, 2), (24, 1), (19, 3), (16, 8)),),
        (((5, 27), (5, 2), (26, 2), (26, 27), (16, 19), (5, 27)),),
    )
    for index, (key, paths) in enumerate(zip(('comments', 'retweets', 'likes', 'bookmarks'), icons)):
        x = index * (ENGAGEMENT_SIZE[0] // 4) + 4
        for path in paths:
            draw.line([(x + u, TWEET_METADATA_HEIGHT + 12 + v) for u, v in path], fill=color, width=3, joint='curve')
        draw.text((x + 45, TWEET_METADATA_HEIGHT + 27), str(counts[key]), font=font(34), fill=color, anchor='lm')
    return image


def draw_tweet_frame(image, profile, hook, has_quote, counts, metadata):
    left = max(0, min(profile['x'], hook['x']) - TWEET_PADDING)
    top = max(0, min(profile['y'], hook['y']) - TWEET_PADDING)
    right = min(WIDTH, max(profile['x'] + PROFILE_BOX[0], hook['x'] + HOOK_BOX[0]) + TWEET_PADDING)
    text_height = TWEET_QUOTE_TOP + TWEET_QUOTE_HEIGHT if has_quote else TWEET_BODY_HEIGHT
    row_top = max(profile['y'] + PROFILE_BOX[1], hook['y'] + text_height) + TWEET_FOOTER_GAP
    bottom = row_top + ENGAGEMENT_SIZE[1] + TWEET_FOOTER_GAP
    ImageDraw.Draw(image).rounded_rectangle(
        (left, top, right - 1, bottom - 1), radius=12, fill=TWEET_FILL, outline=TWEET_BORDER, width=4,
    )
    follow_x = right - TWEET_PADDING - FOLLOW_SIZE[0]
    if profile['x'] + PROFILE_BOX[0] + TWEET_PADDING > follow_x:
        follow_x = left + TWEET_PADDING
    image.alpha_composite(follow_image(), (follow_x, profile['y'] + 30))
    row = engagement_image(counts, metadata).resize(
        (right - left - 2 * TWEET_PADDING, ENGAGEMENT_SIZE[1]), Image.Resampling.LANCZOS,
    )
    image.alpha_composite(row, (left + TWEET_PADDING, row_top))


def header_png(root, brand, width=WIDTH, part=None):
    if part == 'profile':
        image = profile_image(root, brand.get('avatar_id'))
    elif part == 'hook':
        image = hook_image(brand.get('hook', ''), brand.get('quote', ''))
    elif part == 'follow':
        image = follow_image()
    elif part == 'engagement':
        image = engagement_image(brand['engagement'], brand['post_metadata'])
    else:
        image = Image.new('RGBA', (WIDTH, FOOTAGE_TOP))
        profile = brand.get('profile_position', PROFILE_ORIGIN)
        hook_position = brand.get('hook_position', HOOK_ORIGIN)
        hook, quote = brand.get('hook', '').strip(), brand.get('quote', '').strip()
        if hook or quote:
            profile = {**profile, 'y': min(profile['y'], PROFILE_FOOTER_MAX_Y)}
            if quote:
                hook_position = {**hook_position, 'y': min(hook_position['y'], HOOK_FOOTER_MAX_Y)}
            draw_tweet_frame(image, profile, hook_position, bool(quote),
                             brand.get('engagement') or decorative_counts(''),
                             brand.get('post_metadata') or decorative_metadata(''))
        for layer, position in (
            (profile_image(root, brand.get('avatar_id')), profile),
            (hook_image(hook, quote), hook_position),
        ):
            image.alpha_composite(layer, (position['x'], position['y']))
    if width != WIDTH:
        image = image.resize((width, round(FOOTAGE_TOP * width / WIDTH)), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, format='PNG')
    return data.getvalue()

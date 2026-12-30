"""Map SubRip cues onto the same retained intervals as the video."""
import re

_TIMESTAMP = r'(\d{2,}:\d{2}:\d{2}[,.]\d{3})'
_TIMING = re.compile(rf'^{_TIMESTAMP}\s*-->\s*{_TIMESTAMP}')


def _milliseconds(text: str) -> int:
    h, m, s, ms = map(int, re.split('[:,.]', text))
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def _timestamp(ms: int) -> str:
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02},{fraction:03}'


def retime_srt(text: str, intervals: list[tuple[float, float | None]]) -> str:
    cues = []
    for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n').replace('\r', '\n').strip()):
        lines = block.lstrip('\ufeff').splitlines()
        for i, line in enumerate(lines[:2]):
            timing = _TIMING.match(line.strip())
            if timing and i + 1 < len(lines):
                cues.append((_milliseconds(timing[1]), _milliseconds(timing[2]), '\n'.join(lines[i + 1:])))
                break
    cues.sort(key=lambda cue: cue[0])
    output = []
    offset = 0
    for start, end in intervals:
        left = round(start * 1000)
        right = round(end * 1000) if end is not None else None
        for begin, finish, payload in cues:
            if right is not None and begin >= right:
                break
            a = max(begin, left)
            b = min(finish, right) if right is not None else finish
            if a < b:
                timing = f'{_timestamp(offset + a - left)} --> {_timestamp(offset + b - left)}'
                output.append(f'{len(output) + 1}\n{timing}\n{payload}\n')
        if right is not None:
            offset += right - left
    return '\n'.join(output)
